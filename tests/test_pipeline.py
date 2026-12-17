"""End-to-end mocked pipeline tests covering priorities, experience, Excel loading, and security."""

from __future__ import annotations

import base64
import csv
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
from types import SimpleNamespace

import openpyxl

from job_alert.clients import BrevoClient, HttpClient, OpenAIMatcher, TavilyClient
from job_alert.config import IST, Config
from job_alert.pipeline import load_company_rows, run_pipeline
from job_alert.rules import EMAIL_COLUMNS
from job_alert.state import StateStore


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


class MockOpenAIClient:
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


def test_end_to_end_pipeline_priorities_experience_xlsx_and_security(tmp_path, monkeypatch) -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    monkeypatch.setenv("SENDER_EMAIL", "sender@example.com")
    monkeypatch.setenv("TO_EMAIL", "user@gmail.com")
    monkeypatch.setenv("BREVO_API_KEY", "super-secret-brevo-key")
    monkeypatch.setenv("TAVILY_API_KEY", "super-secret-tavily-key")
    monkeypatch.setenv("OPENAI_API_KEY", "super-secret-openai-key")

    companies_csv = tmp_path / "companies.csv"
    companies_csv.write_text(
        "\n".join(
            [
                "company_name,website,careers,official_email,hr_email",
                "BrokenCo,https://broken.example.com,https://broken.example.com/careers,hr@broken.example.com,",
                "AlphaCo,https://alphaco.in,https://alphaco.in/careers,hello@alphaco.in,",
                "BetaCo,https://betaco.in,https://betaco.in/careers,contact@betaco.in,talent@betaco.in",
                "NoEmailCo,https://noemail.in,https://noemail.in/careers,,",
            ]
        ),
        encoding="utf-8",
    )
    state_path = tmp_path / "state.json"

    # AlphaCo has 7 jobs on Greenhouse:
    # - Priority 1 (2h ago): Power BI Developer (with XSS + CSV formula prefix test via another role or description)
    # - Priority 1 (3h ago): Unconfirmed Data Analyst (excluded)
    # - Priority 1 (10h ago): =Tableau Developer <script>alert(1)</script> (formula + XSS escaping)
    # - Priority 2 (30h ago): Analytics Engineer
    # - Priority 2 (40h ago): Snowflake BI Engineer
    # - Priority 3 (50h ago): Data Engineer (overflow #6, skipped)
    # - Date-only BI Engineer (rejected)
    alpha_jobs = [
        {
            "title": "Power BI Developer",
            "location": {"name": "Bengaluru, India"},
            "content": "<p>Minimum 3-5 years in Power BI and DAX.</p>",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/1",
            "first_published": (now - timedelta(hours=2)).isoformat(),
        },
        {
            "title": "Data Analyst",
            "location": {"name": "Remote - India"},
            "content": "2+ years experience.",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/2",
            "first_published": (now - timedelta(hours=3)).isoformat(),
        },
        {
            "title": "=Tableau Developer <script>alert(1)</script>",
            "location": {"name": "Remote"},
            "content": "4+ years of dashboarding.",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/3",
            "first_published": (now - timedelta(hours=10)).isoformat(),
        },
        {
            "title": "Analytics Engineer",
            "location": {"name": "Bangalore"},
            "content": "",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/4",
            "first_published": (now - timedelta(hours=30)).isoformat(),
        },
        {
            "title": "Snowflake BI Engineer",
            "location": {"name": "Bangalore"},
            "content": "",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/5",
            "first_published": (now - timedelta(hours=40)).isoformat(),
        },
        {
            "title": "Data Engineer",
            "location": {"name": "Bangalore"},
            "content": "",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/6",
            "first_published": (now - timedelta(hours=50)).isoformat(),
        },
        {
            "title": "BI Engineer",
            "location": {"name": "Bangalore"},
            "content": "",
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/7",
            "first_published": "2026-12-17",
        },
    ]

    # BetaCo has a newer job (1 hour ago), but it is Priority 3 ("Senior Data Engineer"),
    # so Priority 1 AlphaCo jobs should appear BEFORE BetaCo's Priority 3 job!
    beta_jobs = [
        {
            "title": "Senior Data Engineer",
            "location": "India",
            "isRemote": True,
            "descriptionPlain": "Requires 6+ years in data pipelines.",
            "jobUrl": "https://jobs.ashbyhq.com/betaco/101",
            "publishedAt": (now - timedelta(hours=1)).isoformat(),
        }
    ]

    http_session = MockHttpSession(
        routes={
            "https://alphaco.in/careers": MockHttpResponse(
                "https://alphaco.in/careers",
                '<a href="https://boards.greenhouse.io/alphaco">Jobs</a>',
            ),
            "https://boards-api.greenhouse.io/v1/boards/alphaco/jobs?content=true": MockHttpResponse(
                "https://boards-api.greenhouse.io/v1/boards/alphaco/jobs?content=true",
                json_data={"jobs": alpha_jobs},
            ),
            "https://betaco.in/careers": MockHttpResponse(
                "https://betaco.in/careers",
                '<a href="https://jobs.ashbyhq.com/betaco">Jobs</a>',
            ),
            "https://api.ashbyhq.com/posting-api/job-board/betaco": MockHttpResponse(
                "https://api.ashbyhq.com/posting-api/job-board/betaco",
                json_data={"jobs": beta_jobs},
            ),
            "https://noemail.in/careers": MockHttpResponse("https://noemail.in/careers", "<html>No emails</html>"),
        },
        failing_urls={"https://broken.example.com/careers"},
    )

    tavily_session = MockTavilySession(
        {
            ("Power BI Developer", "linkedin.com"): [
                {"url": "https://www.linkedin.com/jobs/view/1001", "title": "Power BI Developer", "content": "Bengaluru"}
            ],
            ("=Tableau Developer", "linkedin.com"): [
                {"url": "https://www.linkedin.com/jobs/view/1003", "title": "Tableau Developer", "content": "Remote"}
            ],
            ("Senior Data Engineer", "naukri.com"): [
                {
                    "url": "https://www.naukri.com/job-listings-senior-data-engineer-betaco-101",
                    "title": "Senior Data Engineer",
                    "content": "Remote India",
                }
            ],
        }
    )

    openai_client = MockOpenAIClient(
        picks={
            "Power BI Developer": "https://www.linkedin.com/jobs/view/1001",
            "=Tableau Developer <script>alert(1)</script>": "https://www.linkedin.com/jobs/view/1003",
            "Senior Data Engineer": "https://www.naukri.com/job-listings-senior-data-engineer-betaco-101",
        }
    )
    brevo_session = MockBrevoSession()

    store = StateStore(state_path)
    cfg = Config(
        openai_model="gpt-6-luna",
        role_keywords=(),
        tavily_budget=15,
        state_path=str(state_path),
        companies_path=str(companies_csv),
        now=now,
    )
    logs: list[str] = []

    res = run_pipeline(
        config=cfg,
        state_store=store,
        http_client=HttpClient(session=http_session),
        tavily_client=TavilyClient(budget=15, state_store=store, session=tavily_session),
        matcher=OpenAIMatcher(model="gpt-6-luna", client=openai_client),
        brevo_client=BrevoClient(session=brevo_session),
        logger=logs.append,
    )

    assert res["sent"] is True
    assert len(res["rows"]) == 3
    # Priority 1 newest first (Power BI 2h ago, Tableau 10h ago), then Priority 3 (Senior Data Engineer 1h ago)
    assert [r[5] for r in res["rows"]] == [
        "Power BI Developer",
        "=Tableau Developer <script>alert(1)</script>",
        "Senior Data Engineer",
    ]
    assert [r[6] for r in res["rows"]] == ["Priority 1", "Priority 1", "Priority 3"]
    assert [r[7] for r in res["rows"]] == ["3-5 years", "4+ years", "Senior (6+ years)"]
    assert res["rows"][0][8] == "Website, LinkedIn"
    assert res["rows"][0][9] == "Bangalore"
    assert res["rows"][0][11] == "Yes"
    assert res["rows"][0][13] == "Not publicly listed"

    assert res["rows"][2][8] == "Website, Naukri"
    assert res["rows"][2][13] == "talent@betaco.in"
    assert res["rows"][2][14] == "1 hour before"

    joined_logs = "\n".join(logs)
    assert "ERROR BrokenCo" in joined_logs
    assert "SKIP NoEmailCo: website or official email not found" in joined_logs
    assert "SKIP AlphaCo | Data Engineer: exceeded max 5" in joined_logs
    assert "SKIP AlphaCo | BI Engineer: missing or date-only posted time" in joined_logs
    assert "SKIP AlphaCo | Data Analyst: not confirmed on LinkedIn or Naukri" in joined_logs
    assert "super-secret" not in joined_logs
    assert "super-secret" not in state_path.read_text(encoding="utf-8")

    # Verify Brevo email payload: HTML escaped + BOTH CSV and XLSX attachments sanitized
    payload = brevo_session.payloads[0]
    assert "<script>" not in payload["htmlContent"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in payload["htmlContent"]
    assert len(payload["attachment"]) == 2
    assert payload["attachment"][0]["name"].endswith(".csv")
    assert payload["attachment"][1]["name"].endswith(".xlsx")

    csv_bytes = base64.b64decode(payload["attachment"][0]["content"])
    csv_rows = list(csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    assert csv_rows[0] == EMAIL_COLUMNS
    assert csv_rows[2][5].startswith("'=")

    xlsx_bytes = base64.b64decode(payload["attachment"][1]["content"])
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True)
    ws = wb["Job Tracker"]
    xlsx_rows = list(ws.iter_rows(values_only=True))
    wb.close()
    assert list(xlsx_rows[0]) == EMAIL_COLUMNS
    assert str(xlsx_rows[2][5]).startswith("'=")

    # Second run in same slot is skipped unless FORCE=true
    res2 = run_pipeline(
        config=cfg,
        state_store=StateStore(state_path),
        http_client=HttpClient(session=http_session),
        tavily_client=TavilyClient(budget=15, state_store=store, session=tavily_session),
        matcher=OpenAIMatcher(model="gpt-6-luna", client=openai_client),
        brevo_client=BrevoClient(session=brevo_session),
        logger=lambda _: None,
    )
    assert res2["sent"] is False
    assert res2["reason"] == "already_sent"

    cfg_force = Config(
        openai_model="gpt-6-luna",
        role_keywords=(),
        tavily_budget=15,
        force=True,
        state_path=str(state_path),
        companies_path=str(companies_csv),
        now=now,
    )
    res3 = run_pipeline(
        config=cfg_force,
        state_store=StateStore(state_path),
        http_client=HttpClient(session=http_session),
        tavily_client=TavilyClient(budget=15, state_store=store, session=tavily_session),
        matcher=OpenAIMatcher(model="gpt-6-luna", client=openai_client),
        brevo_client=BrevoClient(session=brevo_session),
        logger=lambda _: None,
    )
    assert res3["sent"] is True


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
        matcher=OpenAIMatcher(model="gpt-6-luna", client=MockOpenAIClient({})),
        brevo_client=BrevoClient(session=brevo_session),
        logger=lambda _: None,
    )

    assert res["sent"] is True
    assert res["rows"] == []
    payload = brevo_session.payloads[0]
    assert "No jobs met all the rules" in payload["htmlContent"]
    assert "attachment" not in payload


def test_load_company_rows_supports_xlsx_even_with_csv_extension(tmp_path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Job Tracker"
    ws.append(["Company Name", "Company Website Link", "Official Company E-mail"])
    ws.append(["Globant", "https://www.globant.com", "info@globant.com"])
    ws.append(["Thoughtworks", None, None])

    fake_csv_path = tmp_path / "companies.csv"
    wb.save(fake_csv_path)
    wb.close()

    loaded = load_company_rows(fake_csv_path)
    assert loaded == [
        {
            "company_name": "Globant",
            "website": "https://www.globant.com",
            "official_email": "info@globant.com",
        },
        {"company_name": "Thoughtworks"},
    ]


def test_workspace_companies_csv_loads_all_50_companies() -> None:
    repo_csv = Path(__file__).resolve().parent.parent / "companies.csv"
    loaded = load_company_rows(repo_csv)
    assert len(loaded) == 50
    assert loaded[0]["company_name"] == "Globant"
    assert loaded[-1]["company_name"] == "YASH Technologies"
