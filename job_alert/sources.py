"""Company discovery, official ATS/Schema.org extractors, and LinkedIn/Naukri confirmation."""

from __future__ import annotations

from datetime import datetime
import json
import re
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from job_alert.clients import HttpClient, OpenAIMatcher, TavilyClient
from job_alert.rules import extract_experience_level
from job_alert.state import StateStore

_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
_ASSET_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".woff", ".woff2",
)
_HR_LOCAL_RE = re.compile(r"^(?:hr|careers?|jobs|recruit(?:ing|ment)?|talent|hiring|people)")
_GENERAL_LOCAL_RE = re.compile(r"^(?:info|contact|hello|support|team)")
_ATS_PATTERNS = {
    "greenhouse": re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)"),
    "lever": re.compile(r"jobs(?:\.eu)?\.lever\.co/([\w-]+)"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([\w.-]+)"),
    "smartrecruiters": re.compile(r"jobs\.smartrecruiters\.com/([\w.-]+)"),
    "workday": re.compile(r"https?://([\w-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)"),
}
_AGGREGATOR_DOMAINS = {
    "linkedin.com",
    "naukri.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "indeed.com",
    "wikipedia.org",
    "crunchbase.com",
    "ambitionbox.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "youtube.com",
    "github.com",
    "bloomberg.com",
    "zaubacorp.com",
    "tracxn.com",
    "pitchbook.com",
    "wellfound.com",
    "angel.co",
    "ycombinator.com",
    "foundit.in",
    "instahyre.com",
}


def normalize_url(url: str) -> str:
    """Ensure a URL has an http(s) scheme."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if not cleaned.startswith(("http://", "https://")):
        return "https://" + cleaned
    return cleaned


def host_matches_domain(host: str, domain: str) -> bool:
    """Return True if host equals domain or is a subdomain of domain."""
    h = host.lower().split(":")[0].removeprefix("www.")
    d = domain.lower().split(":")[0].removeprefix("www.")
    return bool(h and d) and (h == d or h.endswith("." + d))


def extract_emails_from_html(html_text: str, company_domain: str) -> set[str]:
    """Extract real company-domain email addresses from HTML text and mailto links."""
    soup = BeautifulSoup(html_text, "html.parser")
    candidates: set[str] = set()

    for tag in soup.find_all("a", href=True):
        href = tag["href"].strip()
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?")[0].strip().lower()
            if _EMAIL_RE.fullmatch(addr):
                candidates.add(addr)

    for match in _EMAIL_RE.findall(soup.get_text(" ", strip=True)):
        candidates.add(match.lower())

    valid: set[str] = set()
    for email in candidates:
        if any(email.endswith(ext) for ext in _ASSET_EXTENSIONS):
            continue
        _, _, domain_part = email.partition("@")
        if host_matches_domain(domain_part, company_domain):
            valid.add(email)
    return valid


def pick_official_website_deterministically(
    company_name: str,
    results: list[dict[str, Any]],
) -> Optional[str]:
    """Pick the official company website from Tavily search results without using an LLM."""
    tokens = [t for t in re.findall(r"[a-z0-9]+", company_name.lower()) if len(t) >= 2]
    scored: list[tuple[int, int, str]] = []

    for idx, item in enumerate(results):
        raw_url = item.get("url")
        if not isinstance(raw_url, str) or not raw_url.startswith(("http://", "https://")):
            continue
        parsed = urlparse(raw_url)
        host = parsed.netloc.lower().split(":")[0].removeprefix("www.")
        if not host:
            continue
        if any(host_matches_domain(host, agg) for agg in _AGGREGATOR_DOMAINS):
            continue

        score = 0
        host_compact = re.sub(r"[^a-z0-9]", "", host)
        for tok in tokens:
            if tok in host_compact:
                score += 10
        if parsed.path in ("", "/"):
            score += 3
        if score > 0:
            scored.append((score, -idx, f"https://{parsed.netloc}"))

    if not scored:
        return None
    scored.sort(reverse=True)
    return scored[0][2]


def _pick_best_careers_link(soup: BeautifulSoup, base_url: str, company_domain: str) -> Optional[str]:
    """Select the strongest careers link found on a company page."""
    best: tuple[int, str] = (-1, "")
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        if parsed.scheme not in ("http", "https"):
            continue
        lower_url = full_url.lower()
        text = a.get_text(" ", strip=True).lower()

        is_ats = any(pat.search(full_url) for pat in _ATS_PATTERNS.values())
        same_site = host_matches_domain(parsed.netloc, company_domain)
        if not is_ats and not same_site:
            continue
        if "/blog" in parsed.path.lower():
            continue

        score = 0
        if is_ats:
            score += 20
        if re.search(r"(?:^|[./-])(careers?|jobs?)(?:$|[./-])", lower_url):
            score += 10
        if re.search(r"\b(careers?|jobs|hiring|openings)\b", text):
            score += 5
        if score > best[0]:
            best = (score, full_url)
    return best[1] if best[0] > 0 else None


_COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:technologies|technology|software|solutions|systems|analytics|labs|tech|consulting|services|india|pvt|ltd|inc|corp)\b",
    re.I,
)


def _company_slugs(company_name: str) -> list[str]:
    """Generate clean lowercase URL/ATS slugs for a company name."""
    base_name = company_name.split("|")[0].split("/")[0].split("(")[0].strip()
    variants = [base_name]
    stripped = _COMPANY_SUFFIX_RE.sub(" ", base_name).strip()
    if stripped and stripped.lower() != base_name.lower():
        variants.append(stripped)

    slugs: list[str] = []
    for variant in variants:
        tokens = re.findall(r"[a-z0-9]+", variant.lower())
        if not tokens:
            continue
        compact = "".join(tokens)
        hyphen = "-".join(tokens)
        for cand in (compact, hyphen):
            if cand and cand not in slugs:
                slugs.append(cand)
    return slugs[:4]


def _direct_website_probe(company_name: str, http_client: HttpClient) -> Optional[str]:
    """Try common www.<slug>.com URLs directly before spending a Tavily credit."""
    tokens = [t for t in re.findall(r"[a-z0-9]+", company_name.lower()) if len(t) >= 3]
    primary = tokens[0] if tokens else ""
    for slug in _company_slugs(company_name)[:2]:
        url = f"https://www.{slug}.com"
        resp = http_client.get(url)
        if not resp:
            continue
        snippet = (resp.text or "")[:5000].lower()
        if not primary or primary in snippet or primary in resp.url.lower():
            parsed = urlparse(resp.url)
            if parsed.netloc:
                return f"https://{parsed.netloc}"
            return url
    return None


def merge_profile_row(cached_profile: dict[str, str], row: dict[str, str]) -> dict[str, str]:
    """Merge CSV/Excel row overrides onto a copy of cached_profile."""
    profile = dict(cached_profile)
    for key, val in row.items():
        if val and val.strip():
            cleaned = val.strip()
            if key in ("website", "careers"):
                cleaned = normalize_url(cleaned)
            elif key in ("official_email", "hr_email"):
                cleaned = cleaned.lower()
            profile[key] = cleaned
    return profile


def probe_company_metadata_http(profile: dict[str, str], http_client: HttpClient) -> dict[str, str]:
    """Probe company homepage/careers/contact over HTTP without touching StateStore or Tavily."""
    updated = dict(profile)
    name = (updated.get("company_name") or "").strip()
    if not updated.get("website") and name:
        website = _direct_website_probe(name, http_client)
        if website:
            updated["website"] = website

    if updated.get("website") and not updated.get("probed") and (
        not updated.get("careers") or not updated.get("official_email")
    ):
        parsed_site = urlparse(updated["website"])
        domain = parsed_site.netloc.lower().removeprefix("www.")
        probe_paths = ("", "/careers", "/contact")
        urls = [urljoin(updated["website"].rstrip("/") + "/", p.lstrip("/")) for p in probe_paths]

        emails: set[str] = set()
        for url in urls:
            resp = http_client.get(url)
            if not resp:
                continue
            emails |= extract_emails_from_html(resp.text, domain)
            soup = BeautifulSoup(resp.text, "html.parser")
            if not updated.get("careers"):
                candidate_careers = _pick_best_careers_link(soup, resp.url, domain)
                if candidate_careers:
                    updated["careers"] = candidate_careers
                elif url.rstrip("/").endswith(("/careers", "/jobs")):
                    updated["careers"] = resp.url

        hr_emails = sorted(e for e in emails if _HR_LOCAL_RE.match(e.split("@", 1)[0]))
        general_emails = sorted(e for e in emails if _GENERAL_LOCAL_RE.match(e.split("@", 1)[0]))
        if not updated.get("hr_email") and hr_emails:
            updated["hr_email"] = hr_emails[0]
        if not updated.get("official_email") and emails:
            updated["official_email"] = (general_emails or hr_emails or sorted(emails))[0]
        updated["probed"] = "1"
    return updated


def discover_company_profile(
    row: dict[str, str],
    state_store: StateStore,
    http_client: HttpClient,
    tavily_client: TavilyClient,
    now: datetime,
) -> Optional[dict[str, str]]:
    """Discover and cache website, careers URL, official_email, and hr_email."""
    name = (row.get("company_name") or "").strip()
    if not name:
        return None

    profile = merge_profile_row(state_store.get_company(name), row)
    profile = probe_company_metadata_http(profile, http_client)

    if not profile.get("website"):
        results = tavily_client.search(f"{name} official website", now)
        if not results:
            return None
        website = pick_official_website_deterministically(name, results)
        if not website:
            return None
        profile["website"] = website
        profile = probe_company_metadata_http(profile, http_client)

    state_store.set_company(name, profile)
    return profile


def _iter_job_postings(node: Any) -> list[dict[str, Any]]:
    """Recursively collect schema.org JobPosting objects from JSON-LD data."""
    found: list[dict[str, Any]] = []
    if isinstance(node, list):
        for item in node:
            found.extend(_iter_job_postings(item))
    elif isinstance(node, dict):
        node_type = node.get("@type")
        is_job = node_type == "JobPosting" or (
            isinstance(node_type, list) and "JobPosting" in node_type
        )
        if is_job:
            found.append(node)
        if "@graph" in node:
            found.extend(_iter_job_postings(node["@graph"]))
    return found


def _extract_schema_location(posting: dict[str, Any]) -> str:
    """Extract clean human-readable location text from schema.org JobPosting."""
    parts: list[str] = []

    def collect_place(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                collect_place(item)
        elif isinstance(obj, str):
            if obj.strip():
                parts.append(obj.strip())
        elif isinstance(obj, dict):
            if isinstance(obj.get("name"), str) and obj["name"].strip():
                parts.append(obj["name"].strip())
            addr = obj.get("address")
            if isinstance(addr, dict):
                for field in ("addressLocality", "addressRegion", "addressCountry"):
                    val = addr.get(field)
                    if isinstance(val, str) and val.strip():
                        parts.append(val.strip())
                    elif isinstance(val, dict) and isinstance(val.get("name"), str):
                        parts.append(val["name"].strip())
            elif isinstance(addr, str) and addr.strip():
                parts.append(addr.strip())

    collect_place(posting.get("jobLocation"))
    collect_place(posting.get("applicantLocationRequirements"))

    loc_type = posting.get("jobLocationType")
    if isinstance(loc_type, str) and "TELECOMMUTE" in loc_type.upper():
        parts.append("Remote")
    elif isinstance(loc_type, list) and any("TELECOMMUTE" in str(x).upper() for x in loc_type):
        parts.append("Remote")

    return ", ".join(dict.fromkeys(parts))


def _clean_description_text(raw_text: str, max_chars: int = 4500) -> str:
    """Convert raw HTML or plain text into clean whitespace-normalized plain text."""
    if not raw_text:
        return ""
    if "<" in raw_text and ">" in raw_text:
        text = BeautifulSoup(raw_text, "html.parser").get_text(" ", strip=True)
    else:
        text = " ".join(raw_text.split())
    return text[:max_chars]


def fetch_job_description(job: dict[str, Any], http_client: HttpClient) -> str:
    """Return clean plain-text job description, fetching Workday/SmartRecruiters detail if needed."""
    existing = _clean_description_text(str(job.get("description") or ""))
    if len(existing) >= 80:
        return existing

    detail_url = (job.get("detail_url") or "").strip()
    detail_kind = (job.get("detail_kind") or "").strip()
    if detail_url:
        resp = http_client.get(detail_url)
        if resp:
            try:
                data = resp.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                if detail_kind == "smartrecruiters":
                    sections = ((data.get("jobAd") or {}).get("sections") or {})
                    parts = []
                    for sec in sections.values():
                        if isinstance(sec, dict):
                            title = sec.get("title") or ""
                            body = sec.get("text") or ""
                            if title or body:
                                parts.append(f"{title} {body}".strip())
                    cleaned = _clean_description_text(" ".join(parts))
                    if cleaned:
                        return cleaned
                elif detail_kind == "workday":
                    info = data.get("jobPostingInfo") or {}
                    desc = info.get("jobDescription") or ""
                    cleaned = _clean_description_text(desc)
                    if cleaned:
                        return cleaned
    return existing


def extract_schema_org_jobs(html_text: str, page_url: str) -> list[dict[str, Any]]:
    """Parse schema.org JobPosting JSON-LD blocks from an HTML page."""
    soup = BeautifulSoup(html_text, "html.parser")
    jobs: list[dict[str, Any]] = []
    for script in soup.find_all("script", type=lambda t: isinstance(t, str) and "ld+json" in t.lower()):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for posting in _iter_job_postings(data):
            title = (posting.get("title") or "").strip()
            if not title:
                continue
            url = (posting.get("url") or page_url).strip()
            description = posting.get("description") or ""
            exp_reqs = posting.get("experienceRequirements")
            jobs.append(
                {
                    "title": title,
                    "location": _extract_schema_location(posting),
                    "url": url,
                    "posted": posting.get("datePosted"),
                    "experience": extract_experience_level(title, description, exp_reqs),
                    "description": _clean_description_text(description),
                }
            )
    return jobs


def _fetch_ats_board(
    kind: str,
    identifier: str,
    http_client: HttpClient,
) -> Optional[list[dict[str, Any]]]:
    """Fetch normalized jobs from a single public ATS endpoint."""
    if kind == "greenhouse":
        api_resp = http_client.get(f"https://boards-api.greenhouse.io/v1/boards/{identifier}/jobs?content=true")
        if api_resp is None:
            api_resp = http_client.get(f"https://boards-api.greenhouse.io/v1/boards/{identifier}/jobs")
        if not api_resp:
            return None
        data = api_resp.json().get("jobs", [])
        if not isinstance(data, list):
            return None
        return [
            {
                "title": j.get("title", ""),
                "location": (j.get("location") or {}).get("name", ""),
                "url": j.get("absolute_url", ""),
                "posted": j.get("first_published"),
                "experience": extract_experience_level(j.get("title", ""), j.get("content") or ""),
                "description": _clean_description_text(j.get("content") or ""),
            }
            for j in data
            if isinstance(j, dict)
        ]

    if kind == "lever":
        api_resp = http_client.get(f"https://api.lever.co/v0/postings/{identifier}?mode=json")
        if not api_resp:
            return None
        data = api_resp.json()
        if not isinstance(data, list):
            return None
        results: list[dict[str, Any]] = []
        for j in data:
            if not isinstance(j, dict):
                continue
            cats = j.get("categories") or {}
            loc = cats.get("location") or ""
            if not loc and isinstance(cats.get("allLocations"), list):
                loc = ", ".join(str(x) for x in cats["allLocations"] if x)
            workplace = j.get("workplaceType") or ""
            list_parts = [
                f"{item.get('text', '')} {item.get('content', '')}"
                for item in (j.get("lists") or [])
                if isinstance(item, dict)
            ]
            desc = " ".join(
                part
                for part in [
                    j.get("descriptionPlain") or j.get("description") or "",
                    j.get("additionalPlain") or j.get("additional") or "",
                    *list_parts,
                ]
                if part
            )
            title = j.get("text", "")
            results.append(
                {
                    "title": title,
                    "location": f"{loc} {workplace}".strip(),
                    "url": j.get("hostedUrl", ""),
                    "posted": j.get("createdAt"),
                    "experience": extract_experience_level(title, desc),
                    "description": _clean_description_text(desc),
                }
            )
        return results

    if kind == "ashby":
        api_resp = http_client.get(f"https://api.ashbyhq.com/posting-api/job-board/{identifier}")
        if not api_resp:
            return None
        data = api_resp.json().get("jobs", [])
        if not isinstance(data, list):
            return None
        results = []
        for j in data:
            if not isinstance(j, dict):
                continue
            loc = j.get("location") or ""
            if j.get("isRemote") or str(j.get("workplaceType", "")).lower() == "remote":
                loc = f"{loc} Remote".strip()
            title = j.get("title", "")
            desc = j.get("descriptionPlain") or j.get("descriptionHtml") or ""
            results.append(
                {
                    "title": title,
                    "location": loc,
                    "url": j.get("jobUrl", ""),
                    "posted": j.get("publishedAt"),
                    "experience": extract_experience_level(title, desc),
                    "description": _clean_description_text(desc),
                }
            )
        return results

    if kind == "smartrecruiters":
        api_resp = http_client.get(
            f"https://api.smartrecruiters.com/v1/companies/{identifier}/postings?limit=100"
        )
        if not api_resp:
            return None
        data = api_resp.json().get("content", [])
        if not isinstance(data, list):
            return None
        results = []
        for j in data:
            if not isinstance(j, dict):
                continue
            loc_obj = j.get("location") or {}
            city = (loc_obj.get("city") or "").strip()
            region = (loc_obj.get("region") or "").strip()
            country = (loc_obj.get("country") or "").strip().lower()
            country_label = "India" if country == "in" else country
            loc_parts = [p for p in (city, region, country_label) if p]
            if loc_obj.get("remote"):
                loc_parts.append("Remote")
            title = j.get("name") or ""
            exp_obj = j.get("experienceLevel") or {}
            exp_label = exp_obj.get("label") if isinstance(exp_obj, dict) else ""
            job_id = j.get("id") or ""
            job_url = f"https://jobs.smartrecruiters.com/{identifier}/{job_id}" if job_id else ""
            detail_url = f"https://api.smartrecruiters.com/v1/companies/{identifier}/postings/{job_id}" if job_id else ""
            results.append(
                {
                    "title": title,
                    "location": ", ".join(loc_parts),
                    "url": job_url,
                    "posted": j.get("releasedDate"),
                    "experience": extract_experience_level(title, str(exp_label or "")),
                    "description": str(exp_label or ""),
                    "detail_url": detail_url,
                    "detail_kind": "smartrecruiters",
                }
            )
        return results

    if kind == "workday":
        parts = identifier.split("|", 2)
        if len(parts) != 3:
            return None
        tenant, wd_num, site = parts
        base_host = f"https://{tenant}.{wd_num}.myworkdayjobs.com"
        api_resp = http_client.post(
            f"{base_host}/wday/cxs/{tenant}/{site}/jobs",
            json={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        if not api_resp:
            return None
        data = api_resp.json().get("jobPostings", [])
        if not isinstance(data, list):
            return None
        results = []
        for j in data:
            if not isinstance(j, dict):
                continue
            title = j.get("title") or ""
            ext_path = j.get("externalPath") or ""
            job_url = f"{base_host}/en-US/{site}{ext_path}" if ext_path else ""
            detail_url = f"{base_host}/wday/cxs/{tenant}/{site}{ext_path}" if ext_path else ""
            results.append(
                {
                    "title": title,
                    "location": j.get("locationsText") or "",
                    "url": job_url,
                    "posted": j.get("postedOn"),
                    "experience": extract_experience_level(title),
                    "description": "",
                    "detail_url": detail_url,
                    "detail_kind": "workday",
                }
            )
        return results

    return None


def fetch_official_jobs(
    profile: dict[str, str],
    http_client: HttpClient,
    company_name: str = "",
) -> list[dict[str, Any]]:
    """Fetch open jobs via cached ATS, page ATS detection, direct ATS slug probe, or JSON-LD."""
    cached_ats = (profile.get("ats_board") or "").strip()
    if cached_ats and ":" in cached_ats and cached_ats != "none":
        kind, _, ident = cached_ats.partition(":")
        fetched = _fetch_ats_board(kind, ident, http_client)
        if fetched is not None:
            return fetched

    target_url = profile.get("careers") or profile["website"]
    resp = http_client.get(target_url)
    haystack = f"{target_url} {resp.url} {resp.text}" if resp else target_url

    for kind in ("greenhouse", "lever", "ashby", "smartrecruiters"):
        if m := _ATS_PATTERNS[kind].search(haystack):
            ident = m.group(1)
            fetched = _fetch_ats_board(kind, ident, http_client)
            if fetched is not None:
                profile["ats_board"] = f"{kind}:{ident}"
                return fetched

    if m := _ATS_PATTERNS["workday"].search(haystack):
        ident = f"{m.group(1)}|{m.group(2)}|{m.group(3)}"
        fetched = _fetch_ats_board("workday", ident, http_client)
        if fetched is not None:
            profile["ats_board"] = f"workday:{ident}"
            return fetched

    # Direct free public ATS slug probing when careers page didn't expose an ATS link
    probe_name = company_name or profile.get("company_name") or ""
    if probe_name and cached_ats != "none":
        for slug in _company_slugs(probe_name)[:2]:
            for kind in ("greenhouse", "lever", "ashby", "smartrecruiters"):
                fetched = _fetch_ats_board(kind, slug, http_client)
                if fetched:
                    profile["ats_board"] = f"{kind}:{slug}"
                    return fetched
        profile["ats_board"] = "none"

    if not resp:
        return []

    jobs = extract_schema_org_jobs(resp.text, resp.url)
    seen_urls: set[str] = set()
    site_domain = urlparse(profile["website"]).netloc.lower().removeprefix("www.")
    careers_domain = urlparse(resp.url).netloc.lower().removeprefix("www.")

    soup = BeautifulSoup(resp.text, "html.parser")
    for a in soup.find_all("a", href=True):
        link = urljoin(resp.url, a["href"].strip())
        if link in seen_urls:
            continue
        parsed_link = urlparse(link)
        if parsed_link.scheme not in ("http", "https"):
            continue
        if not (
            host_matches_domain(parsed_link.netloc, site_domain)
            or host_matches_domain(parsed_link.netloc, careers_domain)
        ):
            continue
        if not re.search(r"/(?:job|jobs|position|positions|opening|openings|career|careers)/.+", parsed_link.path, re.I):
            continue
        seen_urls.add(link)
        if len(seen_urls) > 12:
            break
        detail = http_client.get(link)
        if detail:
            jobs.extend(extract_schema_org_jobs(detail.text, detail.url))

    deduped: dict[str, dict[str, Any]] = {}
    for j in jobs:
        key = f"{j.get('url')}||{j.get('title')}"
        deduped[key] = j
    return list(deduped.values())


def _is_valid_external_candidate(url: str, domain: str, path_marker: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.scheme in ("http", "https")
        and host_matches_domain(parsed.netloc, domain)
        and path_marker in parsed.path.lower()
    )


def confirm_external_listing(
    company_name: str,
    official_job: dict[str, Any],
    state_store: StateStore,
    tavily_client: TavilyClient,
    matcher: OpenAIMatcher,
    now: datetime,
    find_all_boards: bool = False,
) -> tuple[dict[str, str], Optional[str]]:
    """Confirm an official job on LinkedIn or Naukri via Tavily + OpenAI matcher."""
    job_url = official_job["url"]
    cached = state_store.get_match(job_url, now)
    if cached is not None:
        return cached, None if cached else "not confirmed on LinkedIn or Naukri (cached)"

    links: dict[str, str] = {}
    for source, domain, marker in (
        ("linkedin", "linkedin.com", "/jobs/view/"),
        ("naukri", "naukri.com", "/job-listings-"),
    ):
        query = f"{company_name} {official_job['title']} {official_job['location_label']} job"
        results = tavily_client.search(query, now, domains=[domain])
        if results is None:
            if links:
                state_store.set_match(job_url, links, now)
                return links, None
            return links, "Tavily budget exhausted"

        candidates = [
            {
                "url": item.get("url", ""),
                "title": item.get("title", ""),
                "text": (item.get("content") or "")[:500],
            }
            for item in results
            if isinstance(item, dict)
            and isinstance(item.get("url"), str)
            and _is_valid_external_candidate(item["url"], domain, marker)
        ]
        if candidates:
            picked = matcher.pick_matching_url(company_name, official_job, candidates)
            if picked:
                links[source] = picked
                if not find_all_boards:
                    break

    state_store.set_match(job_url, links, now)
    if not links:
        return links, "not confirmed on LinkedIn or Naukri"
    return links, None


_SNIPPET_DATE_RE = re.compile(
    r"\b(?:posted\s+today|posted\s+yesterday|\d{1,2}\s+(?:hours?|days?)\s+ago)\b(?!\s*\+)",
    re.I,
)


def _clean_board_title(raw_title: str, company_name: str) -> str:
    """Clean LinkedIn/Naukri search title suffixes down to the job role title."""
    cleaned = raw_title.strip()
    cleaned = re.sub(r"\s*[\-|–]\s*(?:LinkedIn|Naukri\.com).*$", "", cleaned, flags=re.I)
    if " hiring " in cleaned.lower():
        m = re.search(r"\bhiring\s+(.+?)(?:\s+in\s+.+)?$", cleaned, flags=re.I)
        if m:
            cleaned = m.group(1).strip()
    if re.search(rf"^{re.escape(company_name)}\s*[:\-–|]\s*", cleaned, flags=re.I):
        cleaned = re.sub(rf"^{re.escape(company_name)}\s*[:\-–|]\s*", "", cleaned, flags=re.I)
    return cleaned.strip() or raw_title.strip()


def _extract_board_location(raw_title: str, snippet: str) -> str:
    combined = f"{raw_title} {snippet}"
    if re.search(r"\b(?:bangalore|bengaluru)\b", combined, re.I):
        return "Bangalore"
    if re.search(
        r"\b(?:remote\s*(?:-|–|\(|in)?\s*india|india\s*(?:-|–|\()?remote|work\s+from\s+home)\b",
        combined,
        re.I,
    ):
        return "Remote"
    if m := re.search(r"\bin\s+([A-Z][a-zA-Z\s,.-]{2,40}?)(?:\s*\||$)", raw_title):
        return m.group(1).strip(" ,.-")
    return "Not specified"


def search_board_fallback_jobs(
    company_name: str,
    tavily_client: TavilyClient,
    now: datetime,
    time_range: str = "week",
) -> list[dict[str, Any]]:
    """Fallback: search LinkedIn/Naukri via Tavily with clean natural query."""
    query = f"{company_name} careers job opening"
    results = tavily_client.search(
        query,
        now,
        domains=["linkedin.com/jobs/view", "naukri.com"],
        time_range=time_range,
    )
    if not results:
        return []

    tokens = [t for t in re.findall(r"[a-z0-9]+", company_name.lower()) if len(t) >= 3]
    primary_token = tokens[0] if tokens else company_name.strip().lower()

    jobs: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = (item.get("url") or "").strip()
        if not url:
            continue

        if _is_valid_external_candidate(url, "linkedin.com", "/jobs/view/"):
            source = "linkedin"
        elif _is_valid_external_candidate(url, "naukri.com", "/job-listings-"):
            source = "naukri"
        else:
            continue

        raw_title = (item.get("title") or "").strip()
        snippet = (item.get("content") or "").strip()
        combined = f"{raw_title} {snippet} {url}"
        if primary_token and primary_token not in combined.lower():
            continue

        clean_title = _clean_board_title(raw_title, company_name)
        location = _extract_board_location(raw_title, snippet)

        posted: Any = item.get("published_date")
        if not posted:
            if m := _SNIPPET_DATE_RE.search(snippet):
                posted = m.group(0)

        jobs.append(
            {
                "title": clean_title,
                "location": location,
                "url": url,
                "posted": posted,
                "within_week_hint": posted is None,
                "experience": extract_experience_level(clean_title, snippet),
                "description": _clean_description_text(snippet),
                "is_website_job": False,
                "source_board": source,
                "external_url": url,
            }
        )
    return jobs
