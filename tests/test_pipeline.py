"""End-to-end mocked pipeline tests covering companies.xlsm macro preservation, 7-day-only filter, and security."""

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

from job_alert.clients import BrevoClient, HttpClient, OpenAIMatcher, TavilyClient
from job_alert.config import IST, Config
from job_alert.pipeline import load_company_rows, run_pipeline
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


def test_end_to_end_pipeline_freshness_only_xlsm_macros_and_security(tmp_path, monkeypatch) -> None:
    now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
    monkeypatch.setenv("SENDER_EMAIL", "sender@example.com")
    monkeypatch.setenv("TO_EMAIL", "user@gmail.com")
    monkeypatch.setenv("BREVO_API_KEY", "super-secret-brevo-key")
    monkeypatch.setenv("TAVILY_API_KEY", "super-secret-tavily-key")
    monkeypatch.setenv("OPENAI_API_KEY", "super-secret-openai-key")

    # Copy real macro-enabled template and write 4 test rows into its 'companies' sheet
    xlsm_path = tmp_path / "companies.xlsm"
    shutil.copyfile(REPO_XLSM, xlsm_path)
    wb_in = openpyxl.load_workbook(xlsm_path, keep_vba=True)
    ws_in = wb_in["companies"]
    for r in range(2, ws_in.max_row + 1):
        for c in range(1, ws_in.max_column + 1):
            ws_in.cell(row=r, column=c).value = None
    ws_in.delete_rows(6, ws_in.max_row - 5)
    test_companies = [
        ("BrokenCo", "https://broken.example.com", "hr@broken.example.com"),
        ("AlphaCo", "https://alphaco.in", "hello@alphaco.in"),
        ("BetaCo", "https://betaco.in", "contact@betaco.in"),
        ("NoEmailCo", "https://noemail.in", None),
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
            "title": "Power BI Developer",
            "location": {"name": "Bengaluru, India"},
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/1",
            "first_published": (now - timedelta(hours=2)).isoformat(),
        },
        {
            "title": "Software Engineer",  # Non-BI role in Mumbai -> still included under 7-day-only rule!
            "location": {"name": "Mumbai, India"},
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/2",
            "first_published": (now - timedelta(hours=3)).isoformat(),
        },
        {
            "title": "=Tableau Developer <script>alert(1)</script>",
            "location": {"name": "Remote"},
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/3",
            "first_published": (now - timedelta(hours=10)).isoformat(),
        },
        {
            "title": "BI Engineer",
            "location": {"name": "Bangalore"},
            "absolute_url": "https://boards.greenhouse.io/alphaco/jobs/7",
            "first_published": "2026-12-01",  # > 7 days old -> rejected!
        },
    ]

    beta_jobs = [
        {
            "title": "Senior Data Engineer",
            "location": "India",
            "isRemote": True,
            "jobUrl": "https://jobs.ashbyhq.com/betaco/101",
            "publishedAt": "2026-12-16",
        }
    ]

    http_session = MockHttpSession(
        routes={
            "https://broken.example.com": MockHttpResponse("https://broken.example.com", "<html></html>"),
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
            ("NoEmailCo careers job opening", "linkedin.com/jobs/view"): [
                {
                    "url": "https://www.linkedin.com/jobs/view/5555",
                    "title": "NoEmailCo hiring BI Analyst in Bangalore - LinkedIn",
                    "content": "NoEmailCo seeks BI Analyst.",
                    "published_date": None,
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
        companies_path=str(xlsm_path),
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
    # AlphaCo (3 valid: Power BI, Tableau, Software Engineer), NoEmailCo (1 BI Analyst fallback), BetaCo (1 Senior Data Engineer)
    assert len(res["rows"]) == 5

    # Priority 1 -> Priority 3 -> General
    assert [r[5] for r in res["rows"]] == [
        "Priority 1",
        "Priority 1",
        "Priority 1",
        "Priority 3",
        "General",
    ]
    assert [r[6] for r in res["rows"]] == [
        "Power BI Developer",
        "=Tableau Developer <script>alert(1)</script>",
        "BI Analyst",
        "Senior Data Engineer",
        "Software Engineer",
    ]
    # Fallback job without published_date uses Tavily time_range="week" label
    assert res["rows"][2][7] == "LinkedIn"
    assert res["rows"][2][9] == "Within last 7 days (date not listed)"
    assert res["rows"][2][11] == "Not publicly listed"

    # General Software Engineer in Mumbai still included!
    assert res["rows"][4][8] == "Mumbai, India"
    assert res["rows"][4][7] == "Website"

    joined_logs = "\n".join(logs)
    assert "SKIP AlphaCo | BI Engineer: older than 7 days" in joined_logs
    assert "super-secret" not in joined_logs
    assert "super-secret" not in state_path.read_text(encoding="utf-8")

    # Verify Brevo attaches ONLY the populated macro-enabled companies.xlsm with VBA preserved
    payload = brevo_session.payloads[0]
    assert "<script>" not in payload["htmlContent"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in payload["htmlContent"]
    assert len(payload["attachment"]) == 1
    assert payload["attachment"][0]["name"] == "companies.xlsm"

    xlsm_bytes = base64.b64decode(payload["attachment"][0]["content"])
    with zipfile.ZipFile(io.BytesIO(xlsm_bytes)) as zout:
        assert "xl/vbaProject.bin" in zout.namelist()
    wb_out = openpyxl.load_workbook(io.BytesIO(xlsm_bytes), keep_vba=True)
    ws_out = wb_out["companies"]
    out_rows = [[c.value for c in r] for r in ws_out.iter_rows()]
    wb_out.close()

    assert out_rows[0] == EMAIL_COLUMNS
    assert len(out_rows) == 6  # 1 header + 5 jobs
    assert str(out_rows[2][6]).startswith("'=")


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
    assert "No jobs met the 7-day freshness rule" in payload["htmlContent"]
    assert "attachment" not in payload


def test_workspace_companies_xlsm_loads_all_150_companies_and_preserves_vba() -> None:
    loaded = load_company_rows(REPO_XLSM)
    assert len(loaded) == 150
    assert loaded[0]["company_name"] == "Thoughtworks"
    assert loaded[-1]["company_name"] == "Accion Labs"
    with zipfile.ZipFile(REPO_XLSM) as zf:
        assert "xl/vbaProject.bin" in zf.namelist()
