"""End-to-end Job Alert orchestration pipeline with parallel probing and OpenAI JD classification."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
import os
from pathlib import Path
import sys
from typing import Any, Callable, Optional

import openpyxl

from job_alert.clients import (
    BrevoClient,
    HttpClient,
    OpenAIJobClassifier,
    OpenAIMatcher,
    TavilyClient,
)
from job_alert.config import Config
from job_alert.rules import (
    canonical_job_key,
    classify_freshness_bucket,
    evaluate_job,
    format_posted_ist,
    format_relative_posted,
    format_role_priority,
    is_bangalore_or_india_remote,
    is_obviously_non_india_location,
    is_potential_bangalore_or_remote,
    is_within_24_hours,
    parse_posted_time_info,
    priority_label_to_rank,
    sort_jobs_newest_first,
)
from job_alert.sources import (
    confirm_external_listing,
    discover_company_profile,
    fetch_job_description,
    fetch_official_jobs,
    merge_profile_row,
    probe_company_metadata_http,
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


def _filter_fresh_india_candidates(
    raw_jobs: list[dict[str, Any]],
    config: Config,
    now,
    name: str,
    is_fallback: bool,
    logger: Callable[[str], None],
    max_candidates_per_company: int = 10,
) -> list[dict[str, Any]]:
    """Filter jobs by freshness (default 24h) and Bangalore/India-Remote location."""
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

        if is_obviously_non_india_location(loc_label):
            logger(f"SKIP {name} | {job['title']}: non-India location ({loc_label})")
            continue

        if config.strict_bangalore_remote and not is_potential_bangalore_or_remote(loc_label):
            logger(f"SKIP {name} | {job['title']}: non-Bangalore/non-Remote ({loc_label})")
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

        freshness_bucket = classify_freshness_bucket(
            posted_dt,
            now,
            is_exact_time=is_exact,
            date_not_listed=date_not_listed,
            max_age_hours=config.max_age_hours,
        )
        if freshness_bucket is None:
            logger(f"SKIP {name} | {job['title']}: older than {config.max_age_hours} hours")
            continue

        is_website = bool(job.get("is_website_job", not is_fallback))
        source_board = job.get("source_board")
        ext_url = job.get("external_url") or job.get("url")
        matching.append(
            {
                **job,
                "posted": posted_dt,
                "is_exact_time": is_exact,
                "date_not_listed": date_not_listed,
                "freshness_bucket": freshness_bucket,
                "location_label": loc_label,
                "role_priority": role_priority,
                "is_website_job": is_website,
                "website_url": job["url"] if is_website else "",
                "linkedin_url": ext_url if source_board == "linkedin" else "",
                "naukri_url": ext_url if source_board == "naukri" else "",
            }
        )

    matching = sort_jobs_newest_first(matching, lambda j: j["posted"])
    return matching[:max_candidates_per_company]


def consolidate_candidates(
    items: list[tuple[str, dict[str, str], dict[str, Any]]],
) -> list[tuple[str, dict[str, str], dict[str, Any]]]:
    """Consolidate duplicate listings across Website, LinkedIn, and Naukri into one entry."""
    consolidated: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    key_to_idx: dict[tuple[str, str, str], int] = {}
    url_to_idx: dict[str, int] = {}

    for name, profile, job in items:
        loc_for_key = job.get("strict_location") or job.get("ai_location") or job.get("location_label") or ""
        c_key = canonical_job_key(name, job["title"], loc_for_key)
        urls = [
            u for u in (
                job.get("website_url"),
                job.get("linkedin_url"),
                job.get("naukri_url"),
                job.get("url"),
            )
            if u
        ]

        existing_idx = key_to_idx.get(c_key)
        if existing_idx is None:
            for u in urls:
                if u in url_to_idx:
                    existing_idx = url_to_idx[u]
                    break

        if existing_idx is None:
            idx = len(consolidated)
            merged_profile = dict(profile)
            merged_job = dict(job)
            consolidated.append((name, merged_profile, merged_job))
            key_to_idx[c_key] = idx
            for u in urls:
                url_to_idx[u] = idx
            continue

        _, cur_profile, cur_job = consolidated[existing_idx]
        for mail_key in ("website", "official_email", "hr_email"):
            if not cur_profile.get(mail_key) and profile.get(mail_key):
                cur_profile[mail_key] = profile[mail_key]

        for url_key in ("website_url", "linkedin_url", "naukri_url"):
            if not cur_job.get(url_key) and job.get(url_key):
                cur_job[url_key] = job[url_key]
        if job.get("is_website_job"):
            cur_job["is_website_job"] = True
            if job.get("url"):
                cur_job["url"] = job["url"]

        if cur_job.get("freshness_bucket") != "verified" and job.get("freshness_bucket") == "verified":
            cur_job["freshness_bucket"] = "verified"
            cur_job["posted"] = job["posted"]
            cur_job["is_exact_time"] = job.get("is_exact_time", True)
            cur_job["date_not_listed"] = job.get("date_not_listed", False)

        cur_rank = priority_label_to_rank(cur_job.get("ai_priority"))
        new_rank = priority_label_to_rank(job.get("ai_priority"))
        if new_rank < cur_rank:
            cur_job["ai_priority"] = job.get("ai_priority")
        if int(job.get("ai_score") or 0) > int(cur_job.get("ai_score") or 0):
            cur_job["ai_score"] = job.get("ai_score")
        if (
            (not cur_job.get("ai_experience") or cur_job["ai_experience"].lower() == "not specified")
            and job.get("ai_experience")
        ):
            cur_job["ai_experience"] = job["ai_experience"]

        for u in urls:
            url_to_idx[u] = existing_idx

    return consolidated


def _format_ai_location(location_clean: str, work_mode: str) -> str:
    loc = (location_clean or "Not Specified").strip()
    mode = (work_mode or "Not Specified").strip()
    if mode in ("Not Specified", ""):
        return loc
    if mode.lower() in loc.lower():
        return loc
    return f"{loc} ({mode})"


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
    location_label = (job.get("ai_location") or job.get("location_label") or "").strip() or "Not specified"
    posted = job["posted"]
    is_exact_time = bool(job.get("is_exact_time", True))
    date_not_listed = bool(job.get("date_not_listed", False))

    ai_priority = job.get("ai_priority") or format_role_priority(job.get("role_priority"))
    ai_score = job.get("ai_score")
    priority_cell = f"{ai_priority} ({ai_score}/100)" if ai_score is not None else ai_priority

    ai_exp = (job.get("ai_experience") or "").strip()
    role_cell = (
        f"{job['title']} [{ai_exp}]"
        if ai_exp and ai_exp.lower() != "not specified"
        else job["title"]
    )

    website_job_link = (job.get("website_url") or (job["url"] if job.get("is_website_job", True) else "")) or "-"
    linkedin_link = links.get("linkedin") or job.get("linkedin_url") or "-"
    naukri_link = links.get("naukri") or job.get("naukri_url") or "-"

    source_labels: list[str] = []
    if website_job_link != "-":
        source_labels.append("Website")
    if linkedin_link != "-":
        source_labels.append("LinkedIn")
    if naukri_link != "-":
        source_labels.append("Naukri")
    posted_source = ", ".join(source_labels)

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

    if not all([company_name, role_cell, posted_source, posted_ist]):
        return None, "missing required output fields"

    return [
        company_name,
        website,
        website_job_link,
        linkedin_link,
        naukri_link,
        priority_cell,
        role_cell,
        posted_source,
        location_label,
        posted_ist,
        within_24h,
        official_email,
        hr_email,
        relative_posted,
    ], None


def _probe_company_worker(
    raw_row: dict[str, str],
    cached_profile: dict[str, str],
    http: HttpClient,
) -> tuple[str, dict[str, str], list[dict[str, Any]], Optional[Exception]]:
    """Run thread-safe HTTP profile probing and ATS fetching for a single company."""
    name = (raw_row.get("company_name") or "").strip()
    try:
        profile = merge_profile_row(cached_profile, raw_row)
        profile = probe_company_metadata_http(profile, http)
        raw_jobs: list[dict[str, Any]] = []
        if profile.get("website"):
            raw_jobs = fetch_official_jobs(profile, http, company_name=name)
        return name, profile, raw_jobs, None
    except Exception as exc:
        return name, cached_profile, [], exc


def log_runtime_diagnostics(
    config: Config,
    slot: str,
    last_sent: Optional[str],
    logger: Callable[[str], None],
) -> None:
    """Log safe startup environment and secret-presence diagnostics without exposing secrets."""
    runtime = "GitHub Actions" if os.getenv("GITHUB_ACTIONS") == "true" else "Local"
    logger(f"ENV_DIAG: runtime={runtime} python={sys.version.split()[0]} cwd={os.getcwd()}")
    logger(
        f"ENV_DIAG: companies_path={config.companies_path} "
        f"(exists={Path(config.companies_path).exists()}) "
        f"state_path={config.state_path} (exists={Path(config.state_path).exists()})"
    )
    logger(
        "ENV_DIAG: secrets_present "
        f"openai={bool(os.getenv('OPENAI_API_KEY') or os.getenv('OPEN_API_KEY'))} "
        f"tavily={bool(os.getenv('TAVILY_API_KEY'))} "
        f"brevo={bool(os.getenv('BREVO_API_KEY'))} "
        f"sender={bool(os.getenv('SENDER_EMAIL') or os.getenv('SMTP_USER'))} "
        f"to_override={bool(os.getenv('TO_EMAIL'))}"
    )
    logger(
        f"ENV_DIAG: slot={slot} last_sent={last_sent} force={config.force} "
        f"budget={config.tavily_budget} max_age_hours={config.max_age_hours} "
        f"strict_blr_remote={config.strict_bangalore_remote}"
    )


def run_pipeline(
    config: Config,
    state_store: Optional[StateStore] = None,
    http_client: Optional[HttpClient] = None,
    tavily_client: Optional[TavilyClient] = None,
    matcher: Optional[OpenAIMatcher] = None,
    brevo_client: Optional[BrevoClient] = None,
    classifier: Optional[OpenAIJobClassifier] = None,
    logger: Callable[[str], None] = print,
    max_workers: int = 10,
) -> dict[str, Any]:
    """Run the full job alert pipeline and return an execution summary."""
    now = config.effective_now()
    slot = compute_slot(now)

    store = state_store or StateStore(config.state_path)
    store.load()
    log_runtime_diagnostics(config, slot, store.last_sent, logger)

    if store.last_sent == slot and not config.force:
        logger(f"Already sent for this slot ({slot})")
        return {"sent": False, "reason": "already_sent", "slot": slot, "rows": []}

    http = http_client or HttpClient()
    tavily = tavily_client or TavilyClient(budget=config.tavily_budget, state_store=store)
    openai_matcher = matcher or OpenAIMatcher(model=config.openai_model)
    job_classifier = classifier or OpenAIJobClassifier(model=config.openai_model)
    emailer = brevo_client or BrevoClient()

    pre_candidates: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    fallback_queue: list[tuple[str, dict[str, str]]] = []
    rows: list[list[str]] = []

    try:
        company_rows = load_company_rows(config.companies_path)
        valid_rows: list[tuple[dict[str, str], dict[str, str]]] = []
        for raw_row in company_rows:
            name = (raw_row.get("company_name") or "").strip()
            if not name:
                logger("SKIP <unnamed>: missing company_name")
                continue
            valid_rows.append((raw_row, store.get_company(name)))

        # Phase 1: Parallel HTTP homepage + public ATS probing
        if max_workers > 1 and len(valid_rows) > 1:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                probe_results = list(
                    pool.map(
                        lambda item: _probe_company_worker(item[0], item[1], http),
                        valid_rows,
                    )
                )
        else:
            probe_results = [
                _probe_company_worker(raw_row, cached, http)
                for raw_row, cached in valid_rows
            ]

        for (raw_row, _), (name, profile, raw_jobs, err) in zip(valid_rows, probe_results):
            if err is not None:
                logger(f"ERROR {name}: {type(err).__name__}: {err}")
                continue

            try:
                if not profile.get("website") and tavily.remaining_budget > 0:
                    discovered = discover_company_profile(raw_row, store, http, tavily, now)
                    if discovered and discovered.get("website"):
                        profile = discovered
                        raw_jobs = fetch_official_jobs(profile, http, company_name=name)

                if not profile.get("website"):
                    fallback_queue.append((name, profile or {"company_name": name}))
                    continue

                store.set_company(name, profile)
                kept = _filter_fresh_india_candidates(
                    raw_jobs, config, now, name, is_fallback=False, logger=logger
                )
                logger(f"{name}: {len(kept)} fresh India/Remote candidates (from {len(raw_jobs)} fetched)")
                if kept:
                    for job in kept:
                        pre_candidates.append((name, profile, job))
                else:
                    fallback_queue.append((name, profile))
            except Exception as exc:
                logger(f"ERROR {name}: {type(exc).__name__}: {exc}")

        # Phase 2: Clean Tavily LinkedIn/Naukri fallback for companies without fresh official hits
        fallback_time_range = "day" if config.max_age_hours <= 24 else "week"
        for name, profile in fallback_queue:
            if tavily.remaining_budget <= 0:
                logger(f"SKIP {name}: Tavily budget exhausted during board fallback")
                continue
            try:
                raw_jobs = search_board_fallback_jobs(
                    name, tavily, now, time_range=fallback_time_range
                )
                kept = _filter_fresh_india_candidates(
                    raw_jobs, config, now, name, is_fallback=True, logger=logger
                )
                logger(f"{name}: {len(kept)} fresh board fallback candidates (from {len(raw_jobs)} fetched)")
                for job in kept:
                    pre_candidates.append((name, profile, job))
            except Exception as exc:
                logger(f"ERROR {name} (fallback): {type(exc).__name__}: {exc}")

        # Phase 3: OpenAI gpt-6-luna JD reading, relevance scoring (>= 55), and classification
        qualified_candidates: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        company_kept_counts: dict[str, int] = {}

        for name, profile, job in pre_candidates:
            if company_kept_counts.get(name, 0) >= config.max_jobs_per_company:
                logger(
                    f"SKIP {name} | {job['title']}: "
                    f"exceeded max {config.max_jobs_per_company} qualifying jobs per company"
                )
                continue

            try:
                cached_cls = store.get_classification(job["url"], now)
                if cached_cls is None:
                    full_desc = fetch_job_description(job, http)
                    enriched_job = {**job, "description": full_desc}
                    cached_cls = job_classifier.classify_job(name, enriched_job)
                    store.set_classification(job["url"], cached_cls, now)
            except Exception as exc:
                logger(f"ERROR {name} | {job['title']} (AI classify): {type(exc).__name__}: {exc}")
                continue

            if not cached_cls.get("include"):
                logger(
                    f"SKIP {name} | {job['title']}: "
                    f"AI score {cached_cls.get('relevance_score', 0)}/100 "
                    f"({cached_cls.get('reason') or 'excluded'})"
                )
                continue

            ai_location = _format_ai_location(
                cached_cls["location_clean"], cached_cls["work_mode"]
            )
            strict_loc: Optional[str] = None
            if config.strict_bangalore_remote:
                strict_loc = (
                    is_bangalore_or_india_remote(cached_cls["location_clean"], cached_cls["work_mode"])
                    or is_bangalore_or_india_remote(job.get("location_label"))
                )
                if not strict_loc:
                    logger(
                        f"SKIP {name} | {job['title']}: "
                        f"not Bangalore or India Remote ({ai_location})"
                    )
                    continue

            company_kept_counts[name] = company_kept_counts.get(name, 0) + 1
            qualified_candidates.append(
                (
                    name,
                    profile,
                    {
                        **job,
                        "ai_priority": cached_cls["priority"],
                        "ai_score": cached_cls["relevance_score"],
                        "ai_experience": cached_cls["experience_level"],
                        "ai_location": ai_location,
                        "strict_location": strict_loc or ai_location,
                    },
                )
            )

        # Phase 4: Consolidate duplicates across Website/LinkedIn/Naukri and rank
        qualified_candidates = consolidate_candidates(qualified_candidates)
        qualified_candidates = sorted(
            qualified_candidates,
            key=lambda item: (
                priority_label_to_rank(item[2].get("ai_priority")),
                -int(item[2].get("ai_score") or 0),
                item[2].get("freshness_bucket") != "verified",
                bool(item[2].get("date_not_listed", False)),
                -item[2]["posted"].timestamp(),
            ),
        )

        verified_rows: list[list[str]] = []
        verification_required_rows: list[list[str]] = []
        for name, profile, job in qualified_candidates:
            links: dict[str, str] = {}
            if job.get("linkedin_url"):
                links["linkedin"] = job["linkedin_url"]
            if job.get("naukri_url"):
                links["naukri"] = job["naukri_url"]

            if job.get("website_url") or job.get("is_website_job", True):
                cached_match = store.get_match(job["url"], now)
                if cached_match is not None or tavily.remaining_budget > 0:
                    try:
                        enriched_links, skip_reason = confirm_external_listing(
                            name, job, store, tavily, openai_matcher, now, find_all_boards=True
                        )
                        for k, v in enriched_links.items():
                            if v and k not in links:
                                links[k] = v
                        if not links and skip_reason:
                            logger(f"INFO {name} | {job['title']}: {skip_reason} (keeping Website post)")
                    except Exception as exc:
                        logger(f"WARN {name} | {job['title']}: external confirmation failed ({type(exc).__name__}: {exc})")

            row, row_err = _build_row(name, profile, job, links, now)
            if row is None:
                logger(f"SKIP {name} | {job['title']}: {row_err}")
                continue
            if job.get("freshness_bucket") == "verified":
                verified_rows.append(row)
            else:
                verification_required_rows.append(row)

        rows = verified_rows + verification_required_rows
        email_result = emailer.send(
            rows,
            now,
            template_path=config.companies_path,
            verified_rows=verified_rows,
            verification_required_rows=verification_required_rows,
            logger=logger,
        )
        store.last_sent = slot
        return {
            "sent": True,
            "reason": "ok",
            "slot": slot,
            "rows": rows,
            "verified_rows": verified_rows,
            "verification_required_rows": verification_required_rows,
            "email_result": email_result,
        }
    finally:
        store.save(now)
