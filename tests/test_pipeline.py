"""End-to-end mocked pipeline tests covering OpenAI JD classification, companies.xlsm macros, and caching."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
import zipfile

import openpyxl

from job_alert.clients import (
    BrevoClient,
    HttpClient,
    OpenAIJobClassifier,
    OpenAIMatcher,
    TavilyClient,
)
from job_alert.config import IST, Config
from job_alert.pipeline import consolidate_candidates, load_company_rows, run_pipeline
from job_alert.rules import EMAIL_COLUMNS
from job_alert.state import StateStore

REPO_XLSM = Path(__file__).resolve().parent.parent / "companies.xlsm"


class MockHttpResponse:
    def __init__(self, url: str, text: str = "", json_data=None, ok: bool = True, status_code: int = 200):
        self.url = url
        self.text = text
        self._json = json_data
        self.ok = ok
        self.status_code = status_code

    def json(self):
        return self._json

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(f"HTTP {self.status_code}")


class MockHttpSession:
    def __init__(self, routes: dict[str, MockHttpResponse], failing_urls: set[str] | None = None):
        self.routes = routes
        self.failing_urls = failing_urls or set()

    def get(self, url: str, **kwargs):
        if url in self.failing_urls:
            raise RuntimeError("simulated company outage")
        return self.routes.get(url, MockHttpResponse(url, ok=False, status_code=404))

    def post(self, url: str, **kwargs):
        return self.routes.get(url, MockHttpResponse(url, ok=False, status_code=404))


class MockTavilySession:
    def __init__(self, mapping: dict[tuple[str, str], list[dict]]):
        self.mapping = mapping
        self.calls: list[dict] = []

    def post(self, url: str, json=None, **kwargs):
        self.calls.append(json or {})
        query = (json or {}).get("query", "")
        domains = (json or {}).get("include_domains") or []
        domain = domains[0] if domains else "*"
        for (q_sub, d), res in self.mapping.items():
            if d == domain and q_sub.lower() in query.lower():
                return MockHttpResponse(url, json_data={"results": res})
        return MockHttpResponse(url, json_data={"results": []})


class MockBrevoSession:
    def __init__(self):
        self.payloads: list[dict] = []

    def post(self, url: str, json=None, **kwargs):
        self.payloads.append(json or {})
        return MockHttpResponse(url, json_data={"messageId": "msg-1"})


class MockOpenAIMatcherClient:
    def __init__(self, picks: dict[str, str | None]):
        self.picks = picks
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        user_content = json.loads(kwargs["messages"][1]["content"])
        title = user_content["official_job"]["title"]
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps({"url": self.picks.get(title)})))
            ]
        )


class MockOpenAIClassifierClient:
    def __init__(self, decisions: dict[str, dict]):
        self.decisions = decisions
        self.classified_titles: list[str] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        user_content = json.loads(kwargs["messages"][1]["content"])
        title = user_content["title"]
        self.classified_titles.append(title)
        payload = self.decisions.get(
            title,
            {
                "include": False,
                "priority": None,
                "relevance_score": 20,
                "experience_level": "Not Specified",
                "location_clean": user_content.get("location", "Not Specified"),
                "work_mode": "Not Specified",
                "reason": "Unrelated role",
            },
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
        )


def test_end_to_end_pipeline_ai_classification_xlsm_macros_and_caching(tmp_path, monkeypatch) -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    monkeypatch.setenv("SENDER_EMAIL", "sender@example.com")
    monkeypatch.setenv("TO_EMAIL", "user@gmail.com")
    monkeypatch.setenv("BREVO_API_KEY", "super-secret-brevo-key")
    monkeypatch.setenv("TAVILY_API_KEY", "super-secret-tavily-key")
    monkeypatch.setenv("OPENAI_API_KEY", "super-secret-openai-key")

    xlsm_path = tmp_path / "companies.xlsm"
    shutil.copyfile(REPO_XLSM, xlsm_path)
    wb_in = openpyxl.load_workbook(xlsm_path, keep_vba=True)
    ws_in = wb_in["companies"]
    for r in range(2, ws_in.max_row + 1):
        for c in range(1, ws_in.max_column + 1):
            ws_in.cell(row=r, column=c).value = None
    ws_in.delete_rows(6, ws_in.max_row - 5)
    test_companies = [
        ("AlphaCo", "https://alphaco.in", "hello@alphaco.in"),
        ("BetaCo", "https://betaco.in", "contact@betaco.in"),
        ("NoEmailCo", "https://noemail.in", None),
        ("EmptyCo", "https://empty.in", None),
    ]
    for idx, (cname, cweb, cmail) in enumerate(test_companies, start=2):
        ws_in.cell(row=idx, column=1).value = cname
        ws_in.cell(row=idx, column=2).value = cweb
        ws_in.cell(row=idx, column=12).value = cmail
    wb_in.save(xlsm_path)
    wb_in.close()

    state_path = tmp_path / "state.json"

    alpha_jobs = [
        {
            # Unconventional title -> Priority 1 (score 92) from JD!
            "title": "=Data Solutions Consultant <script>alert(1)</script>",
            "location": {"name": "Bengaluru, India"},
            "content": "<p>7+ years Power BI, DAX, semantic models, RLS.</p>",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/1",
            "first_published": (now - timedelta(hours=2)).isoformat(),
        },
        {
            # Non-India location -> skipped BEFORE calling OpenAI!
            "title": "BI Engineer",
            "location": {"name": "London, United Kingdom"},
            "content": "<p>Power BI in London.</p>",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/2",
            "first_published": (now - timedelta(hours=1)).isoformat(),
        },
        {
            # Low AI score (< 55) -> rejected by classifier!
            "title": "Junior Service Desk Analyst",
            "location": {"name": "Bangalore"},
            "content": "<p>IT helpdesk support tickets.</p>",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/3",
            "first_published": (now - timedelta(hours=3)).isoformat(),
        },
        {
            # Older than 24h (36h ago) -> excluded under strict 24h rule!
            "title": "Power BI Developer",
            "location": {"name": "Bangalore"},
            "content": "<p>Power BI</p>",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/4",
            "first_published": (now - timedelta(hours=36)).isoformat(),
        },
        {
            # Non-Bangalore Indian city -> skipped BEFORE OpenAI under strict Bangalore/Remote!
            "title": "Tableau Developer",
            "location": {"name": "Hyderabad, India"},
            "content": "<p>Tableau</p>",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/5",
            "first_published": (now - timedelta(hours=2)).isoformat(),
        },
    ]

    beta_jobs = [
        {
            "title": "Cloud Analytics Specialist",
            "location": "India",
            "isRemote": True,
            "descriptionPlain": "6-8 years Snowflake, dbt, Microsoft Fabric.",
            "jobUrl": "https://jobs.ashbyhq.com/betaco/101",
            "publishedAt": "2026-12-16",
        }
    ]

    http_session = MockHttpSession(
        routes={
            "https://alphaco.in": MockHttpResponse(
                "https://alphaco.in",
                '<a href="https://boards.greenhouse.io/alphaco">Jobs</a>',
            ),
            "https://boards-api.greenhouse.io/v1/boards/alphaco/jobs?content=true": MockHttpResponse(
                "https://boards-api.greenhouse.io/v1/boards/alphaco/jobs?content=true",
                json_data={"jobs": alpha_jobs},
            ),
            "https://betaco.in": MockHttpResponse(
                "https://betaco.in",
                '<a href="https://jobs.ashbyhq.com/betaco">Jobs</a>',
            ),
            "https://api.ashbyhq.com/posting-api/job-board/betaco": MockHttpResponse(
                "https://api.ashbyhq.com/posting-api/job-board/betaco",
                json_data={"jobs": beta_jobs},
            ),
            "https://noemail.in": MockHttpResponse("https://noemail.in", "<html>JS portal</html>"),
            "https://empty.in": MockHttpResponse("https://empty.in", "<html>No jobs</html>"),
        }
    )

    tavily_session = MockTavilySession(
        {
            ("Data Solutions Consultant", "linkedin.com"): [
                {
                    "url": "https://www.linkedin.com/jobs/view/1001",
                    "title": "Data Solutions Consultant",
                    "content": "Bengaluru Power BI",
                }
            ],
            ("Data Solutions Consultant", "naukri.com"): [
                {
                    "url": "https://www.naukri.com/job-listings-data-solutions-consultant-alphaco-1001",
                    "title": "Data Solutions Consultant",
                    "content": "Bengaluru Power BI",
                }
            ],
            ("NoEmailCo careers job opening", "linkedin.com/jobs/view"): [
                {
                    "url": "https://www.linkedin.com/jobs/view/5555",
                    "title": "NoEmailCo hiring Azure Data Platform Engineer Remote India - LinkedIn",
                    "content": "Microsoft Fabric, ADF, PySpark pipelines, Remote India, 6+ years.",
                    "published_date": None,
                }
            ],
        }
    )

    classifier_client = MockOpenAIClassifierClient(
        decisions={
            "=Data Solutions Consultant <script>alert(1)</script>": {
                "include": True,
                "priority": "Priority 1",
                "relevance_score": 92,
                "experience_level": "7+ years",
                "location_clean": "Bengaluru",
                "work_mode": "Hybrid",
                "reason": "Strong Power BI and DAX match.",
            },
            "Junior Service Desk Analyst": {
                "include": False,
                "priority": None,
                "relevance_score": 15,
                "experience_level": "0-2 years",
                "location_clean": "Bengaluru",
                "work_mode": "Work from Office",
                "reason": "Service desk, not BI/Data.",
            },
            "Cloud Analytics Specialist": {
                "include": True,
                "priority": "Priority 2",
                "relevance_score": 80,
                "experience_level": "6-8 years",
                "location_clean": "Remote - India",
                "work_mode": "Remote",
                "reason": "Snowflake, dbt, and Fabric analytics engineering.",
            },
            "Azure Data Platform Engineer Remote India": {
                "include": True,
                "priority": "Priority 3",
                "relevance_score": 70,
                "experience_level": "6+ years",
                "location_clean": "Remote - India",
                "work_mode": "Remote",
                "reason": "Microsoft Fabric and PySpark data engineering.",
            },
        }
    )
    brevo_session = MockBrevoSession()
    matcher_client = MockOpenAIMatcherClient(
        {
            "=Data Solutions Consultant <script>alert(1)</script>": "https://www.linkedin.com/jobs/view/1001"
        }
    )

    store = StateStore(state_path)
    cfg = Config(
        openai_model="gpt-6-luna",
        role_keywords=(),
        tavily_budget=15,
        state_path=str(state_path),
        companies_path=str(xlsm_path),
        now=now,
    )
    logs: list[str] = []

    res = run_pipeline(
        config=cfg,
        state_store=store,
        http_client=HttpClient(session=http_session),
        tavily_client=TavilyClient(budget=15, state_store=store, session=tavily_session),
        matcher=OpenAIMatcher(model="gpt-6-luna", client=matcher_client),
        brevo_client=BrevoClient(session=brevo_session),
        classifier=OpenAIJobClassifier(model="gpt-6-luna", client=classifier_client),
        logger=logs.append,
        max_workers=2,
    )

    assert res["sent"] is True
    assert len(res["verified_rows"]) == 1
    assert len(res["verification_required_rows"]) == 2
    assert len(res["rows"]) == 3
    # Non-India London, non-Bangalore Hyderabad, and >24h job skipped BEFORE OpenAI
    assert "BI Engineer" not in classifier_client.classified_titles
    assert "Tableau Developer" not in classifier_client.classified_titles
    assert "Power BI Developer" not in classifier_client.classified_titles

    # Verified Jobs (1 row) -> Priority 1
    assert res["verified_rows"][0][5] == "Priority 1 (92/100)"
    assert res["verified_rows"][0][7] == "Website, LinkedIn"
    assert res["verified_rows"][0][10] == "Yes"

    # Date Verification Required (2 rows) -> Priority 2 + Priority 3
    assert [r[5] for r in res["verification_required_rows"]] == [
        "Priority 2 (80/100)",
        "Priority 3 (70/100)",
    ]
    assert res["verification_required_rows"][1][11] == "Not publicly listed"

    joined_logs = "\n".join(logs)
    assert "ENV_DIAG: runtime=" in joined_logs
    assert "ENV_DIAG: secrets_present openai=True tavily=True brevo=True sender=True to_override=True" in joined_logs
    assert "non-India location (London, United Kingdom)" in joined_logs
    assert "non-Bangalore/non-Remote (Hyderabad, India)" in joined_logs
    assert "older than 24 hours" in joined_logs
    assert "AI score 15/100" in joined_logs
    assert "super-secret" not in joined_logs
    assert "super-secret" not in state_path.read_text(encoding="utf-8")

    # Verify Brevo attaches macro-enabled companies.xlsm with all 3 worksheets + VBA
    payload = brevo_session.payloads[0]
    assert "Verified Jobs (Last 24 Hours)" in payload["htmlContent"]
    assert "Date Verification Required" in payload["htmlContent"]
    assert "<script>" not in payload["htmlContent"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in payload["htmlContent"]
    xlsm_bytes = base64.b64decode(payload["attachment"][0]["content"])
    with zipfile.ZipFile(io.BytesIO(xlsm_bytes)) as zout:
        assert "xl/vbaProject.bin" in zout.namelist()
    wb_out = openpyxl.load_workbook(io.BytesIO(xlsm_bytes), keep_vba=True)
    assert "companies" in wb_out.sheetnames
    assert "Verified Jobs" in wb_out.sheetnames
    assert "Date Verification Required" in wb_out.sheetnames

    verified_sheet_rows = [[c.value for c in r] for r in wb_out["Verified Jobs"].iter_rows()]
    date_req_sheet_rows = [[c.value for c in r] for r in wb_out["Date Verification Required"].iter_rows()]
    companies_sheet_rows = [[c.value for c in r] for r in wb_out["companies"].iter_rows()]
    wb_out.close()

    assert verified_sheet_rows[0] == EMAIL_COLUMNS
    assert date_req_sheet_rows[0] == EMAIL_COLUMNS
    assert companies_sheet_rows[0] == EMAIL_COLUMNS
    assert len(verified_sheet_rows) == 2      # 1 header + 1 verified
    assert len(date_req_sheet_rows) == 3      # 1 header + 2 date verification required
    assert len(companies_sheet_rows) == 4     # 1 header + 3 total
    assert str(verified_sheet_rows[1][6]).startswith("'=")

    # Second run with FORCE=True reuses cached OpenAI classifications (0 new OpenAI calls)
    classifier_client.classified_titles.clear()
    cfg_force = Config(
        openai_model="gpt-6-luna",
        tavily_budget=15,
        force=True,
        state_path=str(state_path),
        companies_path=str(xlsm_path),
        now=now,
    )
    res2 = run_pipeline(
        config=cfg_force,
        state_store=StateStore(state_path),
        http_client=HttpClient(session=http_session),
        tavily_client=TavilyClient(budget=15, state_store=StateStore(state_path), session=tavily_session),
        matcher=OpenAIMatcher(model="gpt-6-luna", client=MockOpenAIMatcherClient({})),
        brevo_client=BrevoClient(session=brevo_session),
        classifier=OpenAIJobClassifier(model="gpt-6-luna", client=classifier_client),
        logger=lambda _: None,
        max_workers=2,
    )
    assert res2["sent"] is True
    assert classifier_client.classified_titles == []


def test_empty_qualifying_jobs_sends_short_no_jobs_email(tmp_path, monkeypatch) -> None:
    now = datetime(2026, 12, 17, 22, 15, tzinfo=IST)
    monkeypatch.setenv("SENDER_EMAIL", "sender@example.com")
    monkeypatch.setenv("TO_EMAIL", "user@gmail.com")
    monkeypatch.setenv("BREVO_API_KEY", "test-key")

    companies_csv = tmp_path / "companies.csv"
    companies_csv.write_text(
        "company_name,website,careers,official_email,hr_email\n"
        "EmptyCo,https://empty.in,https://empty.in/careers,hi@empty.in,\n",
        encoding="utf-8",
    )
    state_path = tmp_path / "state.json"

    http_session = MockHttpSession(
        routes={"https://empty.in/careers": MockHttpResponse("https://empty.in/careers", "<html>No jobs</html>")}
    )
    brevo_session = MockBrevoSession()
    store = StateStore(state_path)
    cfg = Config(state_path=str(state_path), companies_path=str(companies_csv), now=now)

    res = run_pipeline(
        config=cfg,
        state_store=store,
        http_client=HttpClient(session=http_session),
        tavily_client=TavilyClient(budget=15, state_store=store, session=MockTavilySession({})),
        matcher=OpenAIMatcher(model="gpt-6-luna", client=MockOpenAIMatcherClient({})),
        brevo_client=BrevoClient(session=brevo_session),
        classifier=OpenAIJobClassifier(model="gpt-6-luna", client=MockOpenAIClassifierClient({})),
        logger=lambda _: None,
        max_workers=1,
    )

    assert res["sent"] is True
    assert res["rows"] == []
    payload = brevo_session.payloads[0]
    assert "No qualifying Bangalore/India-Remote jobs" in payload["htmlContent"]
    assert "attachment" not in payload


def test_consolidate_candidates_merges_website_linkedin_and_naukri() -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    items = [
        (
            "AlphaCo",
            {"website": "https://alphaco.in", "official_email": "info@alphaco.in"},
            {
                "title": "Senior BI Engineer",
                "url": "https://alphaco.in/jobs/1",
                "website_url": "https://alphaco.in/jobs/1",
                "linkedin_url": "",
                "naukri_url": "",
                "is_website_job": True,
                "posted": now - timedelta(days=1),
                "freshness_bucket": "date_verification_required",
                "ai_priority": "Priority 1",
                "ai_score": 85,
                "strict_location": "Bangalore",
            },
        ),
        (
            "AlphaCo",
            {"website": "https://alphaco.in", "hr_email": "hr@alphaco.in"},
            {
                "title": "Sr. BI Engineer",
                "url": "https://www.linkedin.com/jobs/view/123",
                "website_url": "",
                "linkedin_url": "https://www.linkedin.com/jobs/view/123",
                "naukri_url": "",
                "is_website_job": False,
                "posted": now - timedelta(hours=2),
                "freshness_bucket": "verified",
                "ai_priority": "Priority 1",
                "ai_score": 90,
                "strict_location": "Bangalore",
            },
        ),
        (
            "AlphaCo",
            {"website": "https://alphaco.in"},
            {
                "title": "Senior BI Engineer",
                "url": "https://www.naukri.com/job-listings-sr-bi-123",
                "website_url": "",
                "linkedin_url": "",
                "naukri_url": "https://www.naukri.com/job-listings-sr-bi-123",
                "is_website_job": False,
                "posted": now - timedelta(hours=4),
                "freshness_bucket": "verified",
                "ai_priority": "Priority 1",
                "ai_score": 88,
                "strict_location": "Bangalore",
            },
        ),
    ]
    merged = consolidate_candidates(items)
    assert len(merged) == 1
    _, prof, job = merged[0]
    assert prof["official_email"] == "info@alphaco.in"
    assert prof["hr_email"] == "hr@alphaco.in"
    assert job["website_url"] == "https://alphaco.in/jobs/1"
    assert job["linkedin_url"] == "https://www.linkedin.com/jobs/view/123"
    assert job["naukri_url"] == "https://www.naukri.com/job-listings-sr-bi-123"
    assert job["freshness_bucket"] == "verified"
    assert job["ai_score"] == 90


def test_workspace_companies_xlsm_loads_all_150_companies_and_preserves_vba() -> None:
    loaded = load_company_rows(REPO_XLSM)
    assert len(loaded) == 150
    assert loaded[0]["company_name"] == "Thoughtworks"
    assert loaded[-1]["company_name"] == "Accion Labs"
    with zipfile.ZipFile(REPO_XLSM) as zf:
        assert "xl/vbaProject.bin" in zf.namelist()
