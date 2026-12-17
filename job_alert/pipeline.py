"""End-to-end Job Alert orchestration pipeline."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Callable, Optional

import openpyxl

from job_alert.clients import BrevoClient, HttpClient, OpenAIMatcher, TavilyClient
from job_alert.config import Config
from job_alert.rules import (
    evaluate_job,
    extract_experience_level,
    format_posted_ist,
    format_relative_posted,
    format_role_priority,
    is_within_24_hours,
    parse_posted_time,
    sort_jobs_by_priority_and_date,
    sort_jobs_newest_first,
)
from job_alert.sources import (
    confirm_external_listing,
    discover_company_profile,
    fetch_official_jobs,
)
from job_alert.state import StateStore, compute_slot

_HEADER_ALIASES = {
    "company_name": "company_name",
    "company name": "company_name",
    "website": "website",
    "company website": "website",
    "company website link": "website",
    "careers": "careers",
    "careers link": "careers",
    "careers url": "careers",
    "official_email": "official_email",
    "official email": "official_email",
    "official company e-mail": "official_email",
    "official company email": "official_email",
    "hr_email": "hr_email",
    "hr email": "hr_email",
    "direct hr e-mail": "hr_email",
    "direct hr email": "hr_email",
}


def _map_header(raw_header: Any) -> Optional[str]:
    if raw_header is None:
        return None
    norm = " ".join(str(raw_header).strip().lower().split())
    return _HEADER_ALIASES.get(norm)


def load_company_rows(path: str | Path) -> list[dict[str, str]]:
    """Load company rows from either UTF-8 CSV or an Excel (.xlsx) workbook."""
    p = Path(path)
    with p.open("rb") as fb:
        magic = fb.read(4)

    is_xlsx = magic == b"PK\x03\x04" or p.suffix.lower() in (".xlsx", ".xlsm")
    rows: list[dict[str, str]] = []

    if is_xlsx:
        with p.open("rb") as fb:
            wb = openpyxl.load_workbook(fb, read_only=True, data_only=True)
            try:
                ws = wb["Job Tracker"] if "Job Tracker" in wb.sheetnames else wb.active
                raw_rows = list(ws.iter_rows(values_only=True))
            finally:
                wb.close()
        if not raw_rows:
            return []
        mapped_headers = [_map_header(h) for h in raw_rows[0]]
        for raw in raw_rows[1:]:
            if not raw or not any(v is not None and str(v).strip() for v in raw):
                continue
            item: dict[str, str] = {}
            for col_idx, canon in enumerate(mapped_headers):
                if canon and col_idx < len(raw) and raw[col_idx] is not None:
                    val = str(raw[col_idx]).strip()
                    if val:
                        item[canon] = val
            if item:
                rows.append(item)
        return rows

    with p.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            item = {}
            for k, v in raw.items():
                canon = _map_header(k)
                if canon and v is not None and v.strip():
                    item[canon] = v.strip()
            if item:
                rows.append(item)
    return rows


def _build_row(
    company_name: str,
    profile: dict[str, str],
    job: dict[str, Any],
    links: dict[str, str],
    now,
) -> tuple[Optional[list[str]], Optional[str]]:
    """Build and validate an output row matching EMAIL_COLUMNS."""
    website = (profile.get("website") or "").strip()
    official_email = (profile.get("official_email") or "").strip()
    hr_email = (profile.get("hr_email") or "").strip() or "Not publicly listed"
    location_label = (job.get("location_label") or "").strip()
    posted = job["posted"]
    experience = (job.get("experience") or "").strip() or extract_experience_level(job["title"])
    priority_label = format_role_priority(job.get("role_priority"))

    source_labels = ["Website"]
    if links.get("linkedin"):
        source_labels.append("LinkedIn")
    if links.get("naukri"):
        source_labels.append("Naukri")
    posted_source = ", ".join(source_labels)

    posted_ist = format_posted_ist(posted)
    within_24h = "Yes" if is_within_24_hours(posted, now) else "No"
    relative_posted = format_relative_posted(posted, now)

    mandatory = [
        company_name,
        website,
        job["url"],
        job["title"],
        experience,
        posted_source,
        location_label,
        posted_ist,
        within_24h,
        official_email,
    ]
    if not all(mandatory):
        return None, "missing required output fields"

    return [
        company_name,
        website,
        job["url"],
        links.get("linkedin", "-"),
        links.get("naukri", "-"),
        job["title"],
        priority_label,
        experience,
        posted_source,
        location_label,
        posted_ist,
        within_24h,
        official_email,
        hr_email,
        relative_posted,
    ], None


def run_pipeline(
    config: Config,
    state_store: Optional[StateStore] = None,
    http_client: Optional[HttpClient] = None,
    tavily_client: Optional[TavilyClient] = None,
    matcher: Optional[OpenAIMatcher] = None,
    brevo_client: Optional[BrevoClient] = None,
    logger: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Run the full job alert pipeline and return an execution summary."""
    now = config.effective_now()
    slot = compute_slot(now)

    store = state_store or StateStore(config.state_path)
    store.load()

    if store.last_sent == slot and not config.force:
        logger(f"Already sent for this slot ({slot})")
        return {"sent": False, "reason": "already_sent", "slot": slot, "rows": []}

    http = http_client or HttpClient()
    tavily = tavily_client or TavilyClient(budget=config.tavily_budget, state_store=store)
    openai_matcher = matcher or OpenAIMatcher(model=config.openai_model)
    emailer = brevo_client or BrevoClient()

    candidates: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    rows: list[list[str]] = []

    try:
        company_rows = load_company_rows(config.companies_path)

        for raw_row in company_rows:
            name = (raw_row.get("company_name") or "").strip()
            if not name:
                logger("SKIP <unnamed>: missing company_name")
                continue

            try:
                profile = discover_company_profile(raw_row, store, http, tavily, now)
                if not profile or not profile.get("website") or not profile.get("official_email"):
                    if not profile and tavily.remaining_budget <= 0:
                        logger(f"SKIP {name}: Tavily budget exhausted during website discovery")
                    else:
                        logger(f"SKIP {name}: website or official email not found")
                    continue

                raw_jobs = fetch_official_jobs(profile, http)
                matching_jobs: list[dict[str, Any]] = []
                for job in raw_jobs:
                    ok, loc_label, role_priority, skip_reason = evaluate_job(
                        job,
                        now=now,
                        max_age_days=config.max_age_days,
                        role_keywords=config.role_keywords,
                    )
                    if not ok:
                        logger(f"SKIP {name} | {job.get('title') or '<untitled>'}: {skip_reason}")
                        continue
                    posted_dt = (
                        job["posted"]
                        if hasattr(job.get("posted"), "tzinfo")
                        else parse_posted_time(job.get("posted"))
                    )
                    matching_jobs.append(
                        {
                            **job,
                            "posted": posted_dt,
                            "location_label": loc_label,
                            "role_priority": role_priority,
                        }
                    )

                matching_jobs = sort_jobs_newest_first(matching_jobs, lambda j: j["posted"])
                for overflow in matching_jobs[config.max_jobs_per_company :]:
                    logger(
                        f"SKIP {name} | {overflow['title']}: "
                        f"exceeded max {config.max_jobs_per_company} newest jobs per company"
                    )

                kept = matching_jobs[: config.max_jobs_per_company]
                logger(f"{name}: {len(kept)} recent matching website jobs (from {len(raw_jobs)} fetched)")
                for job in kept:
                    candidates.append((name, profile, job))
            except Exception as exc:
                logger(f"ERROR {name}: {type(exc).__name__}: {exc}")

        candidates = sort_jobs_by_priority_and_date(
            candidates,
            priority_fn=lambda item: int(item[2].get("role_priority") or 99),
            posted_fn=lambda item: item[2]["posted"],
        )

        for name, profile, job in candidates:
            try:
                links, skip_reason = confirm_external_listing(
                    name, job, store, tavily, openai_matcher, now
                )
            except Exception as exc:
                logger(f"ERROR {name} | {job['title']}: {type(exc).__name__}: {exc}")
                continue

            if not links:
                logger(f"SKIP {name} | {job['title']}: {skip_reason or 'not confirmed on LinkedIn or Naukri'}")
                continue

            row, row_err = _build_row(name, profile, job, links, now)
            if row is None:
                logger(f"SKIP {name} | {job['title']}: {row_err}")
                continue
            rows.append(row)

        emailer.send(rows, now)
        store.last_sent = slot
        return {"sent": True, "reason": "ok", "slot": slot, "rows": rows}
    finally:
        store.save(now)
