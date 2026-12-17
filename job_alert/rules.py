"""Pure domain rules: roles, experience, date/time parsing, location matching, sorting, and sanitization."""

from __future__ import annotations

from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import html
import re
from typing import Any, Callable, Optional, Sequence, TypeVar

from bs4 import BeautifulSoup

from job_alert.config import IST

EMAIL_COLUMNS = [
    "Company Name",
    "Company Website Link",
    "Company Job Post (Website) Link",
    "Company Job Post LinkedIn Link",
    "Company Job Post Naukri Link",
    "Job Priority",
    "Job Role",
    "Job Posted Source",
    "Job Location",
    "Job Posted Date & Time (IST)",
    "Posted Within 24 Hours",
    "Official Company E-mail",
    "Direct HR E-mail",
    "Job Posted Hours",
]

PRIORITY_ROLES: dict[int, tuple[str, ...]] = {
    1: (
        "Power BI Developer",
        "Tableau Developer",
        "BI Engineer",
        "Business Intelligence Engineer",
        "Business Intelligence Analyst",
        "Data Analyst",
        "BI Analyst",
        "Senior BI Analyst",
        "Senior BI Engineer",
        "Data Analytics Engineer"
    ),
    2: (
        "Senior Analytics Engineer",
        "Analytics Engineer",
        "Snowflake Analytics Engineer",
        "Snowflake BI Engineer",
        "Databricks BI Engineer",
        "Microsoft Fabric BI Engineer",
        "Microsoft Fabric Engineer",
        "Microsoft Fabric Analytics Engineer",
    ),
    3: (
        "Senior Data Engineer",
        "Data Engineer",
        "Microsoft Fabric Data Engineer",
        "Snowflake Data Engineer",
    ),
}

_DATETIME_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HOURS_AGO_RE = re.compile(r"\b(\d{1,2})\s+hours?\s+ago\b", re.I)
_DAYS_AGO_RE = re.compile(r"\b(\d{1,2})\s+days?\s+ago\b(?!\s*\+)", re.I)
_BANGALORE_RE = re.compile(r"\b(?:bangalore|bengaluru)\b")
_REMOTE_INDICATOR_RE = re.compile(r"\b(?:remote|work\s+from\s+home|wfh|telecommute)\b")
_ALLOWED_REMOTE_PHRASES = (
    re.compile(r"\bwork\s+from\s+home\b"),
    re.compile(r"\b(?:in|across|all\s+over|pan[\s-]+)\s*india\b"),
    re.compile(r"\bremote[\s-]+(?:first|friendly|only|eligible|optional|position|role|job|work)\b"),
    re.compile(r"\b(?:fully|100%)\s+remote\b"),
    re.compile(r"\b(?:remote|wfh|telecommute|virtual|anywhere|global|worldwide|distributed|flexible|india|only|fully)\b"),
)

_EXP_RANGE_RE = re.compile(
    r"\b(\d{1,2})\s*(?:-|–|—|to)\s*(\d{1,2})\+?\s*(?:years?|yrs?)\b",
    re.I,
)
_EXP_PLUS_RE = re.compile(
    r"\b(?:minimum(?:\s+of)?|at\s+least|min\.?)?\s*(\d{1,2})\s*\+\s*(?:years?|yrs?)\b"
    r"|\b(?:minimum(?:\s+of)?|at\s+least)\s*(\d{1,2})\s*(?:years?|yrs?)\b",
    re.I,
)
_SENIORITY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:intern|internship)\b", re.I), "Intern"),
    (re.compile(r"\b(?:fresher|entry[\s-]level|graduate|trainee)\b", re.I), "Entry Level"),
    (re.compile(r"\b(?:junior|jr\.?|associate)\b", re.I), "Junior"),
    (re.compile(r"\bprincipal\b", re.I), "Principal"),
    (re.compile(r"\bstaff\b", re.I), "Staff"),
    (re.compile(r"\blead\b", re.I), "Lead"),
    (re.compile(r"\barchitect\b", re.I), "Architect"),
    (re.compile(r"\bmanager\b", re.I), "Manager"),
    (re.compile(r"\b(?:senior|sr\.?)\b", re.I), "Senior"),
    (re.compile(r"\b(?:mid[\s-]level|intermediate)\b", re.I), "Mid-Level"),
)

T = TypeVar("T")


def _normalize_role_text(text: str) -> str:
    lowered = text.lower()
    lowered = re.sub(r"\bsr\.?\s+", "senior ", lowered)
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered)
    return " ".join(lowered.split())


_COMPILED_PRIORITY_ROLES: list[tuple[int, int, str, re.Pattern[str]]] = sorted(
    [
        (
            len(_normalize_role_text(role)),
            -priority,
            role,
            re.compile(rf"\b{re.escape(_normalize_role_text(role))}\b"),
        )
        for priority, roles in PRIORITY_ROLES.items()
        for role in roles
    ],
    key=lambda item: (item[0], item[1]),
    reverse=True,
)


def match_role_priority(
    title: str,
    role_keywords: Sequence[str] = (),
) -> tuple[Optional[int], Optional[str]]:
    """Match job title against configured keywords or default Priority 1-3 roles.

    Returns (priority_int, matched_role_label) or (None, None) if unmatched.
    """
    norm_title = _normalize_role_text(title)
    if not norm_title:
        return None, None

    matched_priority: Optional[int] = None
    matched_role: Optional[str] = None
    for _, neg_priority, role_name, pattern in _COMPILED_PRIORITY_ROLES:
        if pattern.search(norm_title):
            matched_priority = -neg_priority
            matched_role = role_name
            break

    if role_keywords:
        title_lower = title.lower()
        if not any(kw in title_lower for kw in role_keywords):
            return None, None
        if matched_priority is not None:
            return matched_priority, matched_role
        return 99, "Matched"

    return matched_priority, matched_role


def format_role_priority(priority: Optional[int]) -> str:
    """Format numeric role priority for output columns."""
    if priority in (1, 2, 3):
        return f"Priority {priority}"
    return "General"


def extract_experience_level(
    title: str,
    description: str = "",
    experience_requirements: Any = None,
) -> str:
    """Extract experience level from title, structured requirements, or description."""
    extra_parts: list[str] = []
    structured_years = ""

    if isinstance(experience_requirements, dict):
        months = experience_requirements.get("monthsOfExperience")
        if isinstance(months, (int, float)) and not isinstance(months, bool) and months > 0:
            years_val = months / 12.0
            if years_val.is_integer():
                structured_years = f"{int(years_val)}+ years"
            else:
                structured_years = f"{years_val:.1f}+ years"
        for key in ("description", "name", "value"):
            val = experience_requirements.get(key)
            if isinstance(val, str) and val.strip():
                extra_parts.append(val.strip())
    elif isinstance(experience_requirements, str) and experience_requirements.strip():
        extra_parts.append(experience_requirements.strip())

    raw_desc = " ".join(extra_parts + ([description] if description else []))
    clean_desc = ""
    if raw_desc:
        if "<" in raw_desc and ">" in raw_desc:
            clean_desc = BeautifulSoup(raw_desc, "html.parser").get_text(" ", strip=True)
        else:
            clean_desc = " ".join(raw_desc.split())

    years_label = structured_years
    if not years_label and clean_desc:
        if m := _EXP_RANGE_RE.search(clean_desc):
            lo, hi = int(m.group(1)), int(m.group(2))
            if 0 <= lo <= hi <= 25:
                years_label = f"{lo}-{hi} years"
        if not years_label:
            if m := _EXP_PLUS_RE.search(clean_desc):
                num_str = m.group(1) or m.group(2)
                if num_str:
                    n = int(num_str)
                    if 1 <= n <= 25:
                        years_label = f"{n}+ years"

    seniority = ""
    for pattern, label in _SENIORITY_PATTERNS:
        if pattern.search(title or ""):
            seniority = label
            break

    if seniority and years_label:
        return f"{seniority} ({years_label})"
    if years_label:
        return years_label
    if seniority:
        return seniority
    return "Not specified"


def parse_posted_time_info(
    value: Any,
    now: Optional[datetime] = None,
) -> tuple[Optional[datetime], bool]:
    """Parse an exact, date-only, or relative posted timestamp into IST.

    Returns (posted_ist_datetime, is_exact_time). Naive datetimes without timezone
    and non-date strings are rejected.
    """
    if value is None or isinstance(value, bool):
        return None, False

    if isinstance(value, (int, float)):
        if value >= 1_000_000_000_000:
            return datetime.fromtimestamp(value / 1000.0, tz=IST), True
        if value >= 1_000_000_000:
            return datetime.fromtimestamp(float(value), tz=IST), True
        return None, False

    if not isinstance(value, str):
        return None, False

    s = value.strip()
    if not s:
        return None, False

    if _DATETIME_PREFIX_RE.match(s):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None, False
        if dt.tzinfo is None:
            return None, False
        return dt.astimezone(IST), True

    if _DATE_ONLY_RE.match(s):
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None, False
        return dt.replace(tzinfo=IST), False

    if now is not None:
        now_ist = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
        today_start = now_ist.replace(hour=0, minute=0, second=0, microsecond=0)
        if re.search(r"\bposted\s+today\b|\btoday\b", s, re.I):
            return today_start, False
        if re.search(r"\bposted\s+yesterday\b|\byesterday\b", s, re.I):
            return today_start - timedelta(days=1), False
        if m := _HOURS_AGO_RE.search(s):
            return now_ist - timedelta(hours=int(m.group(1))), True
        if "+" not in s:
            if m := _DAYS_AGO_RE.search(s):
                return today_start - timedelta(days=int(m.group(1))), False

    try:
        dt_rfc = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        return None, False
    if dt_rfc.tzinfo is None:
        return None, False
    return dt_rfc.astimezone(IST), True


def parse_posted_time(value: Any, now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse a posted date/time value and convert it to IST."""
    return parse_posted_time_info(value, now=now)[0]


def normalize_location(text: Optional[str]) -> Optional[str]:
    """Classify location strictly as 'Bangalore', 'Remote', or None.

    Remote qualifies only for India or when no other country/place is named.
    """
    if not text or not text.strip():
        return None

    t = text.lower()
    if _BANGALORE_RE.search(t):
        return "Bangalore"

    if not _REMOTE_INDICATOR_RE.search(t):
        return None

    stripped = t
    for pattern in _ALLOWED_REMOTE_PHRASES:
        stripped = pattern.sub(" ", stripped)

    remaining = re.sub(r"[^a-z]", "", stripped)
    return "Remote" if not remaining else None


def evaluate_job(
    job: dict[str, Any],
    now: datetime,
    max_age_days: int = 7,
    role_keywords: Sequence[str] = (),
) -> tuple[bool, Optional[str], Optional[int], Optional[str]]:
    """Evaluate a job enforcing 7-day freshness (and optional explicit role_keywords)."""
    title = (job.get("title") or "").strip()
    url = (job.get("url") or "").strip()
    if not title or not url:
        return False, None, None, "missing title or url"

    raw_loc = job.get("location")
    loc_str = raw_loc.strip() if isinstance(raw_loc, str) else ""
    location_label = normalize_location(loc_str) or loc_str or "Not specified"

    now_ist = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    raw_posted = job.get("posted")
    if raw_posted is None and job.get("within_week_hint"):
        posted = now_ist
        is_exact_time = False
    elif isinstance(raw_posted, datetime):
        posted = raw_posted.astimezone(IST) if raw_posted.tzinfo else None
        is_exact_time = bool(job.get("is_exact_time", True))
    else:
        posted, is_exact_time = parse_posted_time_info(raw_posted, now=now)

    if posted is None:
        return False, None, None, "missing or unparseable posted date"

    if is_exact_time:
        delta = now_ist - posted
        if delta < timedelta(0):
            return False, None, None, "posted time is in the future"
        if delta > timedelta(days=max_age_days):
            return False, None, None, f"older than {max_age_days} days"
    else:
        day_diff = (now_ist.date() - posted.date()).days
        if day_diff < 0:
            return False, None, None, "posted date is in the future"
        if day_diff > max_age_days:
            return False, None, None, f"older than {max_age_days} days"

    role_priority, _ = match_role_priority(title, role_keywords)
    if role_keywords and role_priority is None:
        return False, None, None, "role keywords mismatch"
    if role_priority is None:
        role_priority = 99

    return True, location_label, role_priority, None


def is_within_24_hours(
    posted: datetime,
    now: datetime,
    is_exact_time: bool = True,
    date_not_listed: bool = False,
) -> bool:
    """Return True when posted is within 24 hours (or today/yesterday for date-only)."""
    if date_not_listed:
        return False
    now_ist = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    posted_ist = posted.astimezone(IST) if posted.tzinfo else posted.replace(tzinfo=IST)
    if not is_exact_time:
        return 0 <= (now_ist.date() - posted_ist.date()).days <= 1
    delta = now_ist - posted_ist
    return timedelta(0) <= delta <= timedelta(hours=24)


def format_posted_ist(
    posted: datetime,
    is_exact_time: bool = True,
    date_not_listed: bool = False,
) -> str:
    """Format an aware datetime in IST for email/Excel output."""
    if date_not_listed:
        return "Within last 7 days (date not listed)"
    posted_ist = posted.astimezone(IST) if posted.tzinfo else posted.replace(tzinfo=IST)
    if not is_exact_time:
        return f"{posted_ist.strftime('%d %b %Y')} (time not listed)"
    return posted_ist.strftime("%d %b %Y, %I:%M %p")


def format_relative_posted(
    posted: datetime,
    now: datetime,
    is_exact_time: bool = True,
    date_not_listed: bool = False,
) -> str:
    """Format relative age in hours or days."""
    if date_not_listed:
        return "Within last 7 days"
    now_ist = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    posted_ist = posted.astimezone(IST) if posted.tzinfo else posted.replace(tzinfo=IST)
    if not is_exact_time:
        days = (now_ist.date() - posted_ist.date()).days
        if days <= 0:
            return "Today (time not listed)"
        if days == 1:
            return "1 day ago"
        return f"{days} days ago"
    hours = int((now_ist - posted_ist).total_seconds() // 3600)
    if hours <= 0:
        return "Less than 1 hour before"
    if hours == 1:
        return "1 hour before"
    return f"{hours} hours before"


def sort_jobs_newest_first(items: Sequence[T], key_fn: Callable[[T], datetime]) -> list[T]:
    """Return items sorted newest-first by their posted timestamp."""
    return sorted(items, key=key_fn, reverse=True)


def sort_jobs_by_priority_and_date(
    items: Sequence[T],
    priority_fn: Callable[[T], int],
    posted_fn: Callable[[T], datetime],
) -> list[T]:
    """Sort items by role priority ascending (1 -> 2 -> 3), then newest-first."""
    return sorted(items, key=lambda item: (priority_fn(item), -posted_fn(item).timestamp()))


_INDIA_LOCATION_RE = re.compile(
    r"\b(?:india|bengaluru|bangalore|hyderabad|chennai|pune|mumbai|gurgaon|gurugram|"
    r"noida|delhi|ncr|kolkata|ahmedabad|kochi|coimbatore|jaipur|indore|chandigarh|"
    r"trivandrum|thiruvananthapuram|bhubaneswar|nagpur|vadodara|mysore|mysuru)\b",
    re.I,
)
_FOREIGN_LOCATION_RE = re.compile(
    r"\b(?:london|uk|united\s+kingdom|stockholm|sweden|paris|france|berlin|munich|"
    r"frankfurt|germany|singapore|usa|united\s+states|new\s+york|california|texas|"
    r"seattle|san\s+francisco|austin|chicago|boston|canada|toronto|vancouver|"
    r"australia|sydney|melbourne|poland|warsaw|krakow|romania|bucharest|spain|"
    r"madrid|barcelona|netherlands|amsterdam|ireland|dublin|brazil|sao\s+paulo|"
    r"mexico|argentina|buenos\s+aires|colombia|bogota|medellin|chile|santiago|"
    r"japan|tokyo|china|dubai|uae|switzerland|zurich|austria|vienna|belgium|"
    r"italy|milan|portugal|lisbon|czech|prague|hungary|budapest|bulgaria|sofia|"
    r"serbia|belgrade|moldova|uruguay|costa\s+rica|vietnam|philippines|manila|"
    r"malaysia|kuala\s+lumpur|us|gb|se|de|fr|pl|ro|es|nl|au|sg|ca|br|mx|ar|co)\b",
    re.I,
)


def is_obviously_non_india_location(location: Optional[str]) -> bool:
    """Return True only when location clearly names a foreign country/city without India."""
    if not location or not location.strip():
        return False
    loc = location.strip()
    low = loc.lower()
    if low in ("not specified", "remote", "anywhere", "global", "worldwide"):
        return False
    if re.search(r"\b\d+\s+locations?\b", low):
        return False
    if _INDIA_LOCATION_RE.search(low):
        return False
    return bool(_FOREIGN_LOCATION_RE.search(low))


def priority_label_to_rank(label: Optional[str]) -> int:
    """Convert priority label string into numeric sort rank (1 < 2 < 3 < 99)."""
    mapping = {
        "Priority 1": 1,
        "Priority 2": 2,
        "Priority 3": 3,
    }
    return mapping.get((label or "").strip(), 99)


_NON_BANGALORE_INDIA_CITY_RE = re.compile(
    r"\b(?:hyderabad|chennai|pune|mumbai|gurgaon|gurugram|noida|delhi|ncr|kolkata|"
    r"ahmedabad|kochi|coimbatore|jaipur|indore|chandigarh|trivandrum|"
    r"thiruvananthapuram|bhubaneswar|nagpur|vadodara|mysore|mysuru)\b",
    re.I,
)


def classify_freshness_bucket(
    posted: Optional[datetime],
    now: datetime,
    is_exact_time: bool = True,
    date_not_listed: bool = False,
    max_age_hours: int = 24,
) -> Optional[str]:
    """Classify freshness into 'verified' (exact <=24h), 'date_verification_required', or None."""
    if date_not_listed:
        return "date_verification_required"
    if posted is None:
        return None
    now_ist = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    posted_ist = posted.astimezone(IST) if posted.tzinfo else posted.replace(tzinfo=IST)
    if is_exact_time:
        delta = now_ist - posted_ist
        if timedelta(0) <= delta <= timedelta(hours=max_age_hours):
            return "verified"
        return None
    day_diff = (now_ist.date() - posted_ist.date()).days
    if 0 <= day_diff <= 1:
        return "date_verification_required"
    return None


def is_bangalore_or_india_remote(
    location: Optional[str],
    work_mode: str = "",
) -> Optional[str]:
    """Return 'Bangalore' or 'Remote' when location matches Bangalore or India Remote."""
    direct = normalize_location(location)
    if direct in ("Bangalore", "Remote"):
        return direct
    if work_mode.strip().lower() == "remote":
        loc_str = (location or "").strip()
        if not loc_str or loc_str.lower() in ("not specified", "remote", "anywhere"):
            return "Remote"
        if re.search(r"\bindia\b", loc_str, re.I):
            return normalize_location(f"{loc_str} Remote")
    return None


def is_potential_bangalore_or_remote(location: Optional[str]) -> bool:
    """Pre-filter before OpenAI: allow Bangalore, Remote, ambiguous India, or unspecified."""
    if not location or not location.strip():
        return True
    low = location.strip().lower()
    if low in ("not specified", "india", "remote", "anywhere", "global", "worldwide"):
        return True
    if re.search(r"\b\d+\s+locations?\b", low):
        return True
    if normalize_location(location) in ("Bangalore", "Remote"):
        return True
    if re.search(r"\bindia\b", low) and not is_obviously_non_india_location(location):
        if re.search(r"\b(?:remote|bangalore|bengaluru)\b", low):
            return True
        if "hybrid" not in low and not _NON_BANGALORE_INDIA_CITY_RE.search(low):
            return True
    return False


def canonical_job_key(company_name: str, title: str, location_label: str) -> tuple[str, str, str]:
    """Return normalized deduplication key for consolidating duplicate job listings."""
    return (
        company_name.strip().lower(),
        _normalize_role_text(title),
        (location_label or "").strip().lower(),
    )


def sanitize_csv_cell(value: object) -> str:
    """Prefix dangerous formula starters to prevent CSV/Excel spreadsheet injection."""
    s = str(value)
    if s == "-":
        return "-"
    if not s:
        return s
    if s[0] in ("=", "+", "-", "@", "\t", "\r") or s.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + s
    return s


def escape_html_cell(value: object) -> str:
    """HTML-escape scraped values and render safe http(s) links."""
    raw = str(value)
    escaped = html.escape(raw, quote=True)
    if raw.startswith(("http://", "https://")):
        return f'<a href="{escaped}">Open</a>'
    return escaped
