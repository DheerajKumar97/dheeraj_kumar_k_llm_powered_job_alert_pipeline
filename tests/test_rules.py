"""Unit tests for roles, experience, config, state, and pure inclusion/formatting rules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from job_alert.config import IST, Config
from job_alert.rules import (
    EMAIL_COLUMNS,
    canonical_job_key,
    classify_freshness_bucket,
    escape_html_cell,
    evaluate_job,
    extract_experience_level,
    format_posted_ist,
    format_relative_posted,
    format_role_priority,
    is_bangalore_or_india_remote,
    is_obviously_non_india_location,
    is_potential_bangalore_or_remote,
    is_within_24_hours,
    match_role_priority,
    normalize_location,
    parse_posted_time,
    parse_posted_time_info,
    priority_label_to_rank,
    sanitize_csv_cell,
    sort_jobs_by_priority_and_date,
    sort_jobs_newest_first,
)
from job_alert.state import StateStore, compute_slot


class TestConfig:
    def test_defaults_use_gpt_6_luna(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_MODEL", raising=False)
        monkeypatch.delenv("ROLE_KEYWORDS", raising=False)
        monkeypatch.delenv("TAVILY_BUDGET", raising=False)
        monkeypatch.delenv("FORCE", raising=False)

        cfg = Config.from_env()
        assert cfg.openai_model == "gpt-6-luna"
        assert cfg.tavily_budget == 15
        assert cfg.role_keywords == ()
        assert cfg.force is False

    def test_rejects_gpt_4o_mini(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
        with pytest.raises(ValueError, match="gpt-4o-mini"):
            Config.from_env()

    def test_parses_role_keywords_and_force(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
        monkeypatch.setenv("ROLE_KEYWORDS", " Python, Backend , , ML ")
        monkeypatch.setenv("TAVILY_BUDGET", "10")
        monkeypatch.setenv("FORCE", "true")

        cfg = Config.from_env()
        assert cfg.role_keywords == ("python", "backend", "ml")
        assert cfg.tavily_budget == 10
        assert cfg.force is True


class TestRolesAndExperience:
    @pytest.mark.parametrize(
        ("title", "expected_priority"),
        [
            ("Power BI Developer", 1),
            ("Tableau Developer", 1),
            ("BI Engineer", 1),
            ("Business Intelligence Engineer", 1),
            ("Business Intelligence Analyst", 1),
            ("Data Analyst", 1),
            ("BI Analyst", 1),
            ("Senior BI Analyst", 1),
            ("SI BI Engineer", 1),
            ("Sr. BI Engineer", 1),
            ("Senior Analytics Engineer", 2),
            ("Analytics Engineer", 2),
            ("Snowflake Analytics Engineer", 2),
            ("Snowflake BI Engineer", 2),
            ("Databricks BI Engineer", 2),
            ("Microsoft Fabric BI Engineer", 2),
            ("Microsoft Fabric Engineer", 2),
            ("Microsoft Fabric Analytics Engineer", 2),
            ("Senior Data Engineer", 3),
            ("Data Engineer", 3),
            ("Microsoft Fabric Data Engineer", 3),
            ("Snowflake Data Engineer", 3),
            ("Frontend Engineer", None),
            ("Product Manager", None),
        ],
    )
    def test_match_role_priority_tiers(self, title: str, expected_priority: int | None) -> None:
        prio, _ = match_role_priority(title)
        assert prio == expected_priority

    def test_role_keywords_override(self) -> None:
        assert match_role_priority("Python Backend Developer", ("python",))[0] == 99
        assert format_role_priority(99) == "General"
        assert format_role_priority(1) == "Priority 1"
        assert match_role_priority("Data Analyst", ("python",)) == (None, None)

    def test_extract_experience_level(self) -> None:
        assert extract_experience_level("Power BI Developer", "<p>Requires 3-5 years of experience</p>") == "3-5 years"
        assert extract_experience_level("Senior BI Analyst", "Minimum 5+ years in SQL") == "Senior (5+ years)"
        assert extract_experience_level("Senior Data Engineer", "") == "Senior"
        assert extract_experience_level("Data Analyst", "", {"monthsOfExperience": 36}) == "3+ years"
        assert extract_experience_level("BI Engineer", "") == "Not specified"


class TestLocationRules:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Bangalore, India", "Bangalore"),
            ("Bengaluru, Karnataka, India", "Bangalore"),
            ("Hybrid - Bengaluru", "Bangalore"),
            ("Remote - India", "Remote"),
            ("Remote (India)", "Remote"),
            ("Work from home - Pan India", "Remote"),
            ("Remote", "Remote"),
            ("Fully Remote", "Remote"),
            ("Remote - Anywhere", "Remote"),
            ("Remote - Global", "Remote"),
            ("Remote - Worldwide", "Remote"),
            ("Remote - Indiana, USA", None),
            ("Remote, IN", None),
            ("Remote - US", None),
            ("Remote - US, India", None),
            ("Remote - EMEA", None),
            ("Remote - UK", None),
            ("Remote - Singapore", None),
            ("Mumbai, India", None),
            ("Hyderabad", None),
            ("", None),
            (None, None),
        ],
    )
    def test_normalize_location(self, raw: str | None, expected: str | None) -> None:
        assert normalize_location(raw) == expected

    @pytest.mark.parametrize(
        ("loc", "expected"),
        [
            ("London, England, United Kingdom", True),
            ("Stockholm, Stockholm County, se", True),
            ("Remote, us, Remote", True),
            ("Paris", True),
            ("Singapore", True),
            ("Bengaluru, India", False),
            ("Hyderabad", False),
            ("5 Locations", False),
            ("Remote", False),
            ("Not specified", False),
            ("", False),
            (None, False),
        ],
    )
    def test_is_obviously_non_india_location(self, loc: str | None, expected: bool) -> None:
        assert is_obviously_non_india_location(loc) is expected

    def test_priority_label_to_rank(self) -> None:
        assert priority_label_to_rank("Priority 1") == 1
        assert priority_label_to_rank("Priority 2") == 2
        assert priority_label_to_rank("Priority 3") == 3
        assert priority_label_to_rank(None) == 99

    def test_classify_freshness_bucket_strict_24h_and_date_verification(self) -> None:
        now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
        assert classify_freshness_bucket(now - timedelta(hours=3), now, is_exact_time=True) == "verified"
        assert classify_freshness_bucket(now - timedelta(hours=24), now, is_exact_time=True) == "verified"
        assert classify_freshness_bucket(now - timedelta(hours=25), now, is_exact_time=True) is None
        assert classify_freshness_bucket(now + timedelta(minutes=10), now, is_exact_time=True) is None
        assert classify_freshness_bucket(datetime(2026, 12, 16, 0, 0, tzinfo=IST), now, is_exact_time=False) == "date_verification_required"
        assert classify_freshness_bucket(datetime(2026, 12, 15, 0, 0, tzinfo=IST), now, is_exact_time=False) is None
        assert classify_freshness_bucket(now, now, is_exact_time=False, date_not_listed=True) == "date_verification_required"

    def test_bangalore_india_remote_and_canonical_key(self) -> None:
        assert is_bangalore_or_india_remote("Bengaluru", "Hybrid") == "Bangalore"
        assert is_bangalore_or_india_remote("Remote - India", "Remote") == "Remote"
        assert is_bangalore_or_india_remote("India", "Remote") == "Remote"
        assert is_bangalore_or_india_remote("Hyderabad", "Hybrid") is None
        assert is_bangalore_or_india_remote("Remote - US", "Remote") is None

        assert is_potential_bangalore_or_remote("Bengaluru, India") is True
        assert is_potential_bangalore_or_remote("Remote - India") is True
        assert is_potential_bangalore_or_remote("5 Locations") is True
        assert is_potential_bangalore_or_remote("Hyderabad, India") is False
        assert is_potential_bangalore_or_remote("London, UK") is False

        assert canonical_job_key("AlphaCo", "Sr. BI Engineer", "Bangalore") == (
            "alphaco",
            "senior bi engineer",
            "bangalore",
        )


class TestDateTimeAndInclusion:
    def test_parse_posted_time_info_supports_exact_date_only_rfc_and_relative(self) -> None:
        now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)

        # Reject naive datetimes, booleans, empty, and 30+ days ago
        assert parse_posted_time_info("2026-12-16T10:30:00") == (None, False)
        assert parse_posted_time_info(True) == (None, False)
        assert parse_posted_time_info(False) == (None, False)
        assert parse_posted_time_info("") == (None, False)
        assert parse_posted_time_info(None) == (None, False)
        assert parse_posted_time_info("Posted 30+ Days Ago", now=now) == (None, False)

        # Date-only ISO string
        dt_only, is_exact = parse_posted_time_info("2026-12-16", now=now)
        assert dt_only == datetime(2026, 12, 16, 0, 0, tzinfo=IST)
        assert is_exact is False

        # RFC 2822 (Tavily published_date)
        dt_rfc, is_exact_rfc = parse_posted_time_info("Thu, 17 Dec 2026 01:30:00 GMT")
        assert dt_rfc == datetime(2026, 12, 17, 7, 0, tzinfo=IST)
        assert is_exact_rfc is True

        # Workday relative strings
        dt_today, exact_today = parse_posted_time_info("Posted Today", now=now)
        assert dt_today == datetime(2026, 12, 17, 0, 0, tzinfo=IST)
        assert exact_today is False

        dt_2d, exact_2d = parse_posted_time_info("Posted 2 Days Ago", now=now)
        assert dt_2d == datetime(2026, 12, 15, 0, 0, tzinfo=IST)
        assert exact_2d is False

    def test_parse_posted_time_converts_utc_and_epoch_ms_to_ist(self) -> None:
        dt = parse_posted_time("2026-12-17T01:30:00Z")
        assert dt is not None
        assert dt.tzinfo == IST
        assert dt.hour == 7 and dt.minute == 0

        epoch_ms = int(datetime(2026, 12, 17, 1, 30, tzinfo=timezone.utc).timestamp() * 1000)
        dt_ms = parse_posted_time(epoch_ms)
        assert dt_ms == dt

    def test_evaluate_job_7_day_boundary_date_only_future_and_priority(self) -> None:
        now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)

        ok_recent, loc, prio, reason = evaluate_job(
            {
                "title": "Senior BI Analyst",
                "url": "https://example.com/jobs/1",
                "location": "Bengaluru",
                "posted": (now - timedelta(days=7)).isoformat(),
            },
            now=now,
        )
        assert ok_recent is True
        assert loc == "Bangalore"
        assert prio == 1
        assert reason is None

        ok_date_only, loc_do, prio_do, reason_do = evaluate_job(
            {
                "title": "Power BI Developer",
                "url": "https://example.com/jobs/1b",
                "location": "Bengaluru",
                "posted": "2026-12-15",
            },
            now=now,
        )
        assert ok_date_only is True
        assert loc_do == "Bangalore"
        assert prio_do == 1
        assert reason_do is None

        ok_old, _, _, reason_old = evaluate_job(
            {
                "title": "Power BI Developer",
                "url": "https://example.com/jobs/2",
                "location": "Bengaluru",
                "posted": (now - timedelta(days=7, minutes=1)).isoformat(),
            },
            now=now,
        )
        assert ok_old is False
        assert "7 days" in (reason_old or "")

        ok_future, _, _, reason_future = evaluate_job(
            {
                "title": "Data Engineer",
                "url": "https://example.com/jobs/3",
                "location": "Bengaluru",
                "posted": (now + timedelta(minutes=5)).isoformat(),
            },
            now=now,
        )
        assert ok_future is False
        assert "future" in (reason_future or "")

        ok_other_loc, loc_other, prio_other, reason_other = evaluate_job(
            {
                "title": "Software Engineer",
                "url": "https://example.com/jobs/4",
                "location": "Mumbai, India",
                "posted": (now - timedelta(hours=2)).isoformat(),
            },
            now=now,
        )
        assert ok_other_loc is True
        assert loc_other == "Mumbai, India"
        assert prio_other == 99
        assert reason_other is None

        ok_hint, loc_hint, prio_hint, reason_hint = evaluate_job(
            {
                "title": "Power BI Developer",
                "url": "https://www.linkedin.com/jobs/view/777",
                "location": "",
                "posted": None,
                "within_week_hint": True,
            },
            now=now,
        )
        assert ok_hint is True
        assert loc_hint == "Not specified"
        assert prio_hint == 1
        assert reason_hint is None

        ok_kw, _, _, reason_kw = evaluate_job(
            {
                "title": "Frontend Engineer",
                "url": "https://example.com/jobs/5",
                "location": "Remote - India",
                "posted": (now - timedelta(hours=2)).isoformat(),
            },
            now=now,
            role_keywords=("python",),
        )
        assert ok_kw is False
        assert "role keywords" in (reason_kw or "")

    def test_within_24_hours_and_formatting(self) -> None:
        now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
        p_3h = now - timedelta(hours=3)
        p_24h = now - timedelta(hours=24)
        p_25h = now - timedelta(hours=25)
        p_20m = now - timedelta(minutes=20)
        p_date_only = datetime(2026, 12, 16, 0, 0, tzinfo=IST)

        assert is_within_24_hours(p_3h, now) is True
        assert is_within_24_hours(p_24h, now) is True
        assert is_within_24_hours(p_25h, now) is False
        assert is_within_24_hours(p_date_only, now, is_exact_time=False) is True
        assert format_relative_posted(p_3h, now) == "3 hours before"
        assert format_relative_posted(p_20m, now) == "Less than 1 hour before"
        assert format_relative_posted(p_date_only, now, is_exact_time=False) == "1 day ago"
        assert format_posted_ist(p_3h) == "17 Dec 2026, 07:00 AM"
        assert format_posted_ist(p_date_only, is_exact_time=False) == "16 Dec 2026 (time not listed)"
        assert format_posted_ist(now, date_not_listed=True) == "Within last 7 days (date not listed)"
        assert is_within_24_hours(now, now, date_not_listed=True) is False
        assert format_relative_posted(now, now, date_not_listed=True) == "Within last 7 days"

    def test_sort_jobs_newest_first_and_by_priority(self) -> None:
        t1 = datetime(2026, 12, 15, 9, 0, tzinfo=IST)
        t2 = datetime(2026, 12, 17, 9, 0, tzinfo=IST)
        t3 = datetime(2026, 12, 16, 9, 0, tzinfo=IST)
        jobs = [
            {"id": "p3_new", "prio": 3, "posted": t2},
            {"id": "p1_old", "prio": 1, "posted": t1},
            {"id": "p1_mid", "prio": 1, "posted": t3},
            {"id": "p2_new", "prio": 2, "posted": t2},
        ]
        ordered_time = sort_jobs_newest_first(jobs, lambda j: j["posted"])
        assert [j["id"] for j in ordered_time[:2]] == ["p3_new", "p2_new"]

        ordered_prio = sort_jobs_by_priority_and_date(
            jobs, lambda j: j["prio"], lambda j: j["posted"]
        )
        assert [j["id"] for j in ordered_prio] == ["p1_mid", "p1_old", "p2_new", "p3_new"]


class TestSanitizationAndState:
    def test_email_columns_match_excel_tracker_fields(self) -> None:
        assert EMAIL_COLUMNS == [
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

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("=SUM(A1:A2)", "'=SUM(A1:A2)"),
            ("+cmd|'/C calc'!A0", "'+cmd|'/C calc'!A0"),
            ("-1+1", "'-1+1"),
            ("@SUM(1,2)", "'@SUM(1,2)"),
            ("\t=1+1", "'\t=1+1"),
            ("  =1+1", "'  =1+1"),
            ("-", "-"),
            ("Normal Title", "Normal Title"),
        ],
    )
    def test_sanitize_csv_cell(self, raw: str, expected: str) -> None:
        assert sanitize_csv_cell(raw) == expected

    def test_escape_html_cell(self) -> None:
        assert escape_html_cell("<script>alert(1)</script>") == "&lt;script&gt;alert(1)&lt;/script&gt;"
        assert (
            escape_html_cell('https://example.com/a?x=1&y="2"')
            == '<a href="https://example.com/a?x=1&amp;y=&quot;2&quot;">Open</a>'
        )
        assert escape_html_cell("javascript:alert(1)") == "javascript:alert(1)"

    def test_compute_slot_boundaries(self) -> None:
        assert compute_slot(datetime(2026, 12, 17, 7, 15, tzinfo=IST)) == "2026-12-17-AM"
        assert compute_slot(datetime(2026, 12, 17, 22, 15, tzinfo=IST)) == "2026-12-17-PM"
        assert compute_slot(datetime(2026, 12, 18, 0, 30, tzinfo=IST)) == "2026-12-17-PM"

    def test_state_store_load_save_and_pruning(self, tmp_path) -> None:
        state_file = tmp_path / "state.json"
        store = StateStore(state_file)
        store.load()
        now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
        store.set_tavily_cache("stale query", ["linkedin.com"], [{"url": "a"}], now - timedelta(days=20))
        store.set_tavily_cache("fresh query", ["linkedin.com"], [{"url": "b"}], now - timedelta(hours=1))
        store.save(now)

        reloaded = StateStore(state_file)
        reloaded.load()
        assert reloaded.get_tavily_cache("stale query", ["linkedin.com"], now) is None
        assert reloaded.get_tavily_cache("fresh query", ["linkedin.com"], now) == [{"url": "b"}]
        assert json.loads(state_file.read_text(encoding="utf-8"))["last_sent"] is None
