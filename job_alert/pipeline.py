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
    format_posted_ist,
    format_relative_posted,
    format_role_priority,
    is_within_24_hours,
    parse_posted_time_info,
    sort_jobs_by_priority_and_date,
    sort_jobs_newest_first,
)
from job_alert.sources import (
    confirm_external_listing,
    discover_company_profile,
    fetch_official_jobs,
    search_board_fallback_jobs,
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
    """Load company rows from Excel (.xlsm/.xlsx) or UTF-8 CSV."""
    p = Path(path)
    with p.open("rb") as fb:
        magic = fb.read(4)

    is_excel = magic == b"PK\x03\x04" or p.suffix.lower() in (".xlsx", ".xlsm")
    rows: list[dict[str, str]] = []

    if is_excel:
        with p.open("rb") as fb:
            wb = openpyxl.load_workbook(fb, read_only=True, data_only=True)
            try:
                if "companies" in wb.sheetnames:
                    ws = wb["companies"]
                elif "Job Tracker" in wb.sheetnames:
                    ws = wb["Job Tracker"]
                else:
                    ws = wb.active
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


def _filter_jobs(
    raw_jobs: list[dict[str, Any]],
    config: Config,
    now,
    name: str,
    is_fallback: bool,
    logger: Callable[[str], None],
) -> list[dict[str, Any]]:
    matching: list[dict[str, Any]] = []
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

        raw_posted = job.get("posted")
        date_not_listed = False
        if raw_posted is None and job.get("within_week_hint"):
            posted_dt = now
            is_exact = False
            date_not_listed = True
        elif hasattr(raw_posted, "tzinfo"):
            posted_dt = raw_posted
            is_exact = bool(job.get("is_exact_time", True))
        else:
            posted_dt, is_exact = parse_posted_time_info(raw_posted, now=now)

        matching.append(
            {
                **job,
                "posted": posted_dt,
                "is_exact_time": is_exact,
                "date_not_listed": date_not_listed,
                "location_label": loc_label,
                "role_priority": role_priority,
                "is_website_job": bool(job.get("is_website_job", not is_fallback)),
            }
        )

    matching = sort_jobs_newest_first(matching, lambda j: j["posted"])
    for overflow in matching[config.max_jobs_per_company :]:
        logger(
            f"SKIP {name} | {overflow['title']}: "
            f"exceeded max {config.max_jobs_per_company} newest jobs per company"
        )
    return matching[: config.max_jobs_per_company]


def _build_row(
    company_name: str,
    profile: dict[str, str],
    job: dict[str, Any],
    links: dict[str, str],
    now,
) -> tuple[Optional[list[str]], Optional[str]]:
    """Build and validate a 14-column row matching companies.xlsm."""
    website = (profile.get("website") or "").strip() or "Not publicly listed"
    official_email = (profile.get("official_email") or "").strip() or "Not publicly listed"
    hr_email = (profile.get("hr_email") or "").strip() or "Not publicly listed"
    location_label = (job.get("location_label") or "").strip() or "Not specified"
    posted = job["posted"]
    is_exact_time = bool(job.get("is_exact_time", True))
    date_not_listed = bool(job.get("date_not_listed", False))
    priority_label = format_role_priority(job.get("role_priority"))
    is_website_job = bool(job.get("is_website_job", True))

    source_labels: list[str] = []
    if is_website_job:
        source_labels.append("Website")
    if links.get("linkedin"):
        source_labels.append("LinkedIn")
    if links.get("naukri"):
        source_labels.append("Naukri")
    posted_source = ", ".join(source_labels)
    website_job_link = job["url"] if is_website_job else "-"

    posted_ist = format_posted_ist(
        posted,
        is_exact_time=is_exact_time,
        date_not_listed=date_not_listed,
    )
    within_24h = "Yes" if is_within_24_hours(
        posted,
        now,
        is_exact_time=is_exact_time,
        date_not_listed=date_not_listed,
    ) else "No"
    relative_posted = format_relative_posted(
        posted,
        now,
        is_exact_time=is_exact_time,
        date_not_listed=date_not_listed,
    )

    if not all([company_name, job.get("title"), posted_source, posted_ist]):
        return None, "missing required output fields"

    return [
        company_name,
        website,
        website_job_link,
        links.get("linkedin", "-"),
        links.get("naukri", "-"),
        priority_label,
        job["title"],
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
    fallback_queue: list[tuple[str, dict[str, str]]] = []
    rows: list[list[str]] = []

    try:
        company_rows = load_company_rows(config.companies_path)

        # Phase 1: Official websites & direct public ATS feeds (free HTTP first)
        for raw_row in company_rows:
            name = (raw_row.get("company_name") or "").strip()
            if not name:
                logger("SKIP <unnamed>: missing company_name")
                continue

            try:
                profile = discover_company_profile(raw_row, store, http, tavily, now)
                if not profile or not profile.get("website"):
                    fallback_queue.append((name, profile or {"company_name": name}))
                    continue

                raw_jobs = fetch_official_jobs(profile, http, company_name=name)
                store.set_company(name, profile)
                kept = _filter_jobs(raw_jobs, config, now, name, is_fallback=False, logger=logger)
                logger(f"{name}: {len(kept)} recent website jobs (from {len(raw_jobs)} fetched)")
                if kept:
                    for job in kept:
                        candidates.append((name, profile, job))
                else:
                    fallback_queue.append((name, profile))
            except Exception as exc:
                logger(f"ERROR {name}: {type(exc).__name__}: {exc}")

        # Phase 2: Clean Tavily LinkedIn/Naukri fallback for companies without official ATS hits
        for name, profile in fallback_queue:
            if tavily.remaining_budget <= 0:
                logger(f"SKIP {name}: Tavily budget exhausted during board fallback")
                continue
            try:
                raw_jobs = search_board_fallback_jobs(name, tavily, now)
                kept = _filter_jobs(raw_jobs, config, now, name, is_fallback=True, logger=logger)
                logger(f"{name}: {len(kept)} recent board fallback jobs (from {len(raw_jobs)} fetched)")
                for job in kept:
                    candidates.append((name, profile, job))
            except Exception as exc:
                logger(f"ERROR {name} (fallback): {type(exc).__name__}: {exc}")

        candidates = sorted(
            candidates,
            key=lambda item: (
                int(item[2].get("role_priority") or 99),
                bool(item[2].get("date_not_listed", False)),
                -item[2]["posted"].timestamp(),
            ),
        )

        seen_rows: set[tuple[str, str, str]] = set()
        for name, profile, job in candidates:
            dedupe_key = (
                name.lower(),
                job["title"].strip().lower(),
                (job.get("location_label") or "").lower(),
            )
            if dedupe_key in seen_rows:
                continue

            if job.get("is_website_job", True):
                links: dict[str, str] = {}
                cached_match = store.get_match(job["url"], now)
                if cached_match is not None or tavily.remaining_budget > 0:
                    try:
                        links, skip_reason = confirm_external_listing(
                            name, job, store, tavily, openai_matcher, now
                        )
                        if not links and skip_reason:
                            logger(f"INFO {name} | {job['title']}: {skip_reason} (keeping Website post)")
                    except Exception as exc:
                        logger(f"WARN {name} | {job['title']}: external confirmation failed ({type(exc).__name__}: {exc})")
            else:
                board = job.get("source_board")
                ext_url = job.get("external_url") or job.get("url")
                links = {board: ext_url} if board in ("linkedin", "naukri") and ext_url else {}

            row, row_err = _build_row(name, profile, job, links, now)
            if row is None:
                logger(f"SKIP {name} | {job['title']}: {row_err}")
                continue
            seen_rows.add(dedupe_key)
            rows.append(row)

        emailer.send(rows, now, template_path=config.companies_path)
        store.last_sent = slot
        return {"sent": True, "reason": "ok", "slot": slot, "rows": rows}
    finally:
        store.save(now)
