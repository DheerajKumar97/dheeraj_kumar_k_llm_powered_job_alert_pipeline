"""Unit tests for company discovery, ATS/Schema.org extractors, and confirmation."""

from __future__ import annotations

from datetime import datetime
import json
from types import SimpleNamespace

import pytest

import job_alert.clients as clients_mod
from job_alert.clients import BrevoClient, HttpClient, OpenAIJobClassifier, OpenAIMatcher, TavilyClient
from job_alert.config import IST
from job_alert.sources import (
    confirm_external_listing,
    discover_company_profile,
    extract_emails_from_html,
    extract_schema_org_jobs,
    fetch_job_description,
    fetch_official_jobs,
    pick_official_website_deterministically,
    search_board_fallback_jobs,
)
from job_alert.state import StateStore


class FakeResponse:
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


class FakeHttpSession:
    def __init__(self, routes: dict[str, FakeResponse], post_routes: dict[str, FakeResponse] | None = None):
        self.routes = routes
        self.post_routes = post_routes or {}
        self.calls: list[str] = []

    def get(self, url: str, **kwargs):
        self.calls.append(url)
        return self.routes.get(url, FakeResponse(url, ok=False, status_code=404))

    def post(self, url: str, **kwargs):
        self.calls.append(url)
        return self.post_routes.get(url, FakeResponse(url, ok=False, status_code=404))


class FakeTavilySession:
    def __init__(self, results_by_domain: dict[str, list[dict]]):
        self.results_by_domain = results_by_domain
        self.calls: list[dict] = []

    def post(self, url: str, json=None, **kwargs):
        self.calls.append(json or {})
        domains = (json or {}).get("include_domains") or ["*"]
        key = domains[0]
        return FakeResponse(url, json_data={"results": self.results_by_domain.get(key, [])})


class FakeOpenAIClient:
    def __init__(self, return_url: str | None):
        self.return_url = return_url
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        content = json.dumps({"url": self.return_url})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


class TestCompanyDiscovery:
    def test_extract_emails_rejects_lookalike_and_assets(self) -> None:
        html_doc = """
        <html><body>
          <img src="hero@2x.png">
          <a href="mailto:careers@postman.com?subject=Hi">Careers</a>
          <p>Contact info@postman.com or fake@evil-postman.com</p>
        </body></html>
        """
        emails = extract_emails_from_html(html_doc, "postman.com")
        assert emails == {"careers@postman.com", "info@postman.com"}

    def test_pick_official_website_skips_aggregators(self) -> None:
        results = [
            {"url": "https://www.linkedin.com/company/razorpay"},
            {"url": "https://www.glassdoor.co.in/Overview/Working-at-Razorpay"},
            {"url": "https://razorpay.com/about"},
        ]
        assert pick_official_website_deterministically("Razorpay", results) == "https://razorpay.com"

    def test_discover_company_profile_discovers_and_caches_without_openai(self, tmp_path) -> None:
        now = datetime(2026, 12, 17, 9, 0, tzinfo=IST)
        store = StateStore(tmp_path / "state.json")
        store.load()

        http_session = FakeHttpSession(
            {
                "https://acme.in/": FakeResponse(
                    "https://acme.in/",
                    '<html><a href="/careers">Careers</a><a href="mailto:hello@acme.in">Email</a></html>',
                ),
                "https://acme.in/careers": FakeResponse(
                    "https://acme.in/careers",
                    '<html><p>Reach jobs@acme.in</p></html>',
                ),
            }
        )
        tavily_session = FakeTavilySession(
            {
                "*": [
                    {"url": "https://www.linkedin.com/company/acme"},
                    {"url": "https://acme.in/"},
                ]
            }
        )
        http = HttpClient(session=http_session)
        tavily = TavilyClient(budget=5, state_store=store, session=tavily_session, api_key="test")

        profile = discover_company_profile(
            {"company_name": "Acme"},
            state_store=store,
            http_client=http,
            tavily_client=tavily,
            now=now,
        )
        assert profile is not None
        assert profile["website"] == "https://acme.in"
        assert profile["careers"] == "https://acme.in/careers"
        assert profile["official_email"] == "hello@acme.in"
        assert profile["hr_email"] == "jobs@acme.in"
        assert len(tavily_session.calls) == 1

        # Second call reuses cached profile without hitting Tavily or HTTP
        http_calls_before = len(http_session.calls)
        profile2 = discover_company_profile(
            {"company_name": "Acme"},
            state_store=store,
            http_client=http,
            tavily_client=tavily,
            now=now,
        )
        assert profile2 == profile
        assert len(tavily_session.calls) == 1
        assert len(http_session.calls) == http_calls_before

    def test_direct_website_and_ats_slug_probing_uses_zero_tavily_credits(self, tmp_path) -> None:
        now = datetime(2026, 12, 17, 9, 0, tzinfo=IST)
        store = StateStore(tmp_path / "state.json")
        store.load()

        http = HttpClient(
            session=FakeHttpSession(
                {
                    "https://www.thoughtworks.com": FakeResponse(
                        "https://www.thoughtworks.com",
                        "<html><title>Thoughtworks</title><a href='/careers'>Careers</a></html>",
                    ),
                    "https://www.thoughtworks.com/careers": FakeResponse(
                        "https://www.thoughtworks.com/careers",
                        "<html><body>Careers page</body></html>",
                    ),
                    "https://boards-api.greenhouse.io/v1/boards/thoughtworks/jobs?content=true": FakeResponse(
                        "https://boards-api.greenhouse.io/v1/boards/thoughtworks/jobs?content=true",
                        json_data={
                            "jobs": [
                                {
                                    "title": "Data Analyst",
                                    "location": {"name": "Bengaluru"},
                                    "absolute_url": "https://boards.greenhouse.io/thoughtworks/jobs/1",
                                    "first_published": "2026-12-17T01:00:00Z",
                                }
                            ]
                        },
                    ),
                }
            )
        )
        tavily_session = FakeTavilySession({})
        tavily = TavilyClient(budget=5, state_store=store, session=tavily_session, api_key="test")

        profile = discover_company_profile({"company_name": "Thoughtworks"}, store, http, tavily, now)
        assert profile is not None
        assert profile["website"] == "https://www.thoughtworks.com"
        assert tavily.remaining_budget == 5

        jobs = fetch_official_jobs(profile, http, company_name="Thoughtworks")
        assert len(jobs) == 1
        assert profile["ats_board"] == "greenhouse:thoughtworks"


class TestJobExtractors:
    def test_greenhouse_lever_ashby_extractors_handle_nulls(self) -> None:
        http = HttpClient(
            session=FakeHttpSession(
                {
                    "https://acme.com/careers": FakeResponse(
                        "https://acme.com/careers",
                        '<iframe src="https://boards.greenhouse.io/embed/job_board?for=acme"></iframe>',
                    ),
                    "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": FakeResponse(
                        "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true",
                        json_data={
                            "jobs": [
                                {
                                    "title": "Senior BI Engineer",
                                    "location": None,
                                    "content": "<p>Requires 4-6 years in BI and SQL.</p>",
                                    "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
                                    "first_published": "2026-12-17T02:00:00Z",
                                }
                            ]
                        },
                    ),
                    "https://leverco.com/careers": FakeResponse(
                        "https://leverco.com/careers",
                        '<a href="https://jobs.lever.co/leverco">Jobs</a>',
                    ),
                    "https://api.lever.co/v0/postings/leverco?mode=json": FakeResponse(
                        "https://api.lever.co/v0/postings/leverco?mode=json",
                        json_data=[
                            {
                                "text": "Power BI Developer",
                                "categories": {"location": "Bengaluru"},
                                "workplaceType": "hybrid",
                                "descriptionPlain": "At least 3 years of Power BI experience.",
                                "hostedUrl": "https://jobs.lever.co/leverco/123",
                                "createdAt": 1797476400000,
                            }
                        ],
                    ),
                    "https://ashbyco.com/careers": FakeResponse(
                        "https://ashbyco.com/careers",
                        '<a href="https://jobs.ashbyhq.com/ashby.co">Jobs</a>',
                    ),
                    "https://api.ashbyhq.com/posting-api/job-board/ashby.co": FakeResponse(
                        "https://api.ashbyhq.com/posting-api/job-board/ashby.co",
                        json_data={
                            "jobs": [
                                {
                                    "title": "Snowflake Analytics Engineer",
                                    "location": "India",
                                    "isRemote": True,
                                    "descriptionPlain": "2+ years with Snowflake and dbt.",
                                    "jobUrl": "https://jobs.ashbyhq.com/ashby.co/abc",
                                    "publishedAt": "2026-12-17T03:00:00Z",
                                }
                            ]
                        },
                    ),
                }
            )
        )

        gh_jobs = fetch_official_jobs({"website": "https://acme.com", "careers": "https://acme.com/careers"}, http)
        assert gh_jobs[0]["title"] == "Senior BI Engineer"
        assert gh_jobs[0]["location"] == ""
        assert gh_jobs[0]["experience"] == "Senior (4-6 years)"

        lv_jobs = fetch_official_jobs({"website": "https://leverco.com", "careers": "https://leverco.com/careers"}, http)
        assert lv_jobs[0]["location"] == "Bengaluru hybrid"
        assert lv_jobs[0]["experience"] == "3+ years"

        ab_jobs = fetch_official_jobs({"website": "https://ashbyco.com", "careers": "https://ashbyco.com/careers"}, http)
        assert ab_jobs[0]["location"] == "India Remote"
        assert ab_jobs[0]["experience"] == "2+ years"

    def test_smartrecruiters_and_workday_extractors(self) -> None:
        http = HttpClient(
            session=FakeHttpSession(
                routes={
                    "https://sr.com/careers": FakeResponse(
                        "https://sr.com/careers",
                        '<a href="https://jobs.smartrecruiters.com/SRCo">Jobs</a>',
                    ),
                    "https://api.smartrecruiters.com/v1/companies/SRCo/postings?limit=100": FakeResponse(
                        "https://api.smartrecruiters.com/v1/companies/SRCo/postings?limit=100",
                        json_data={
                            "content": [
                                {
                                    "id": "sr-1",
                                    "name": "Power BI Developer",
                                    "releasedDate": "2026-12-17T01:00:00Z",
                                    "location": {"city": "Bengaluru", "region": "KA", "country": "in", "remote": False},
                                    "experienceLevel": {"label": "Mid-Senior"},
                                }
                            ]
                        },
                    ),
                    "https://wd.com/careers": FakeResponse(
                        "https://wd.com/careers",
                        '<a href="https://wdco.wd5.myworkdayjobs.com/en-US/Careers">Jobs</a>',
                    ),
                },
                post_routes={
                    "https://wdco.wd5.myworkdayjobs.com/wday/cxs/wdco/Careers/jobs": FakeResponse(
                        "https://wdco.wd5.myworkdayjobs.com/wday/cxs/wdco/Careers/jobs",
                        json_data={
                            "jobPostings": [
                                {
                                    "title": "Senior Data Engineer",
                                    "externalPath": "/job/Bengaluru/Senior-Data-Engineer_R123",
                                    "locationsText": "Bangalore, India",
                                    "postedOn": "Posted Today",
                                }
                            ]
                        },
                    )
                },
            )
        )

        sr_jobs = fetch_official_jobs({"website": "https://sr.com", "careers": "https://sr.com/careers"}, http)
        assert sr_jobs[0]["title"] == "Power BI Developer"
        assert sr_jobs[0]["location"] == "Bengaluru, KA, India"
        assert sr_jobs[0]["url"] == "https://jobs.smartrecruiters.com/SRCo/sr-1"

        wd_jobs = fetch_official_jobs({"website": "https://wd.com", "careers": "https://wd.com/careers"}, http)
        assert wd_jobs[0]["title"] == "Senior Data Engineer"
        assert wd_jobs[0]["posted"] == "Posted Today"
        assert wd_jobs[0]["url"] == "https://wdco.wd5.myworkdayjobs.com/en-US/Careers/job/Bengaluru/Senior-Data-Engineer_R123"

    def test_schema_org_graph_and_telecommute_clean_location(self) -> None:
        html_doc = """
        <html><head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@graph": [
            {
              "@type": "JobPosting",
              "title": "Data Analyst",
              "datePosted": "2026-12-17T04:00:00+05:30",
              "experienceRequirements": {"@type": "OccupationalExperienceRequirements", "monthsOfExperience": 24},
              "jobLocationType": "TELECOMMUTE",
              "applicantLocationRequirements": {"@type": "Country", "name": "India"}
            }
          ]
        }
        </script>
        </head></html>
        """
        jobs = extract_schema_org_jobs(html_doc, "https://example.com/jobs/data-analyst")
        assert len(jobs) == 1
        assert jobs[0]["location"] == "India, Remote"
        assert jobs[0]["url"] == "https://example.com/jobs/data-analyst"
        assert jobs[0]["experience"] == "2+ years"


class TestConfirmationAndOpenAIMatcher:
    def test_openai_matcher_omits_temperature_and_rejects_invented_urls(self) -> None:
        fake_openai = FakeOpenAIClient("https://www.linkedin.com/jobs/view/invented")
        matcher = OpenAIMatcher(model="gpt-6-luna", client=fake_openai)
        picked = matcher.pick_matching_url(
            "Postman",
            {"title": "Python Engineer", "location": "Bangalore", "url": "https://postman.com/jobs/1"},
            [{"url": "https://www.linkedin.com/jobs/view/999", "title": "Python Engineer", "text": "Bangalore"}],
        )
        assert picked is None
        assert "temperature" not in fake_openai.calls[0]
        assert fake_openai.calls[0]["model"] == "gpt-6-luna"
        assert fake_openai.calls[0]["response_format"]["type"] == "json_schema"

    def test_confirm_external_listing_caches_and_respects_budget(self, tmp_path) -> None:
        now = datetime(2026, 12, 17, 9, 0, tzinfo=IST)
        store = StateStore(tmp_path / "state.json")
        store.load()

        tavily_session = FakeTavilySession(
            {
                "linkedin.com": [
                    {"url": "https://www.linkedin.com/company/postman", "title": "Postman", "content": ""},
                    {
                        "url": "https://www.linkedin.com/jobs/view/12345",
                        "title": "Python Engineer - Postman",
                        "content": "Bangalore",
                    },
                ]
            }
        )
        tavily = TavilyClient(budget=1, state_store=store, session=tavily_session, api_key="test")
        matcher = OpenAIMatcher(
            model="gpt-6-luna",
            client=FakeOpenAIClient("https://www.linkedin.com/jobs/view/12345"),
        )
        job = {
            "title": "Python Engineer",
            "location": "Bengaluru",
            "location_label": "Bangalore",
            "url": "https://boards.greenhouse.io/postman/jobs/1",
        }

        links, reason = confirm_external_listing("Postman", job, store, tavily, matcher, now)
        assert reason is None
        assert links == {"linkedin": "https://www.linkedin.com/jobs/view/12345"}
        assert tavily.remaining_budget == 0

        # Second job exceeds budget -> returns budget exhausted without negatively caching
        job2 = {
            "title": "Go Engineer",
            "location": "Bengaluru",
            "location_label": "Bangalore",
            "url": "https://boards.greenhouse.io/postman/jobs/2",
        }
        links2, reason2 = confirm_external_listing("Postman", job2, store, tavily, matcher, now)
        assert links2 == {}
        assert reason2 == "Tavily budget exhausted"
        assert store.get_match(job2["url"], now) is None

    def test_openai_matcher_accepts_open_api_key_alias(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: list[str | None] = []

        def fake_openai_ctor(api_key: str | None = None):
            captured.append(api_key)
            return FakeOpenAIClient(None)

        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("OPEN_API_KEY", "alias-openai-key")
        monkeypatch.setattr(clients_mod, "OpenAI", fake_openai_ctor)

        matcher = OpenAIMatcher(model="gpt-6-luna")
        matcher._get_client()
        assert captured == ["alias-openai-key"]

    def test_brevo_client_accepts_smtp_user_and_defaults_to_email(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = datetime(2026, 12, 17, 9, 0, tzinfo=IST)
        sent_payloads: list[dict] = []

        class FakeBrevoSession:
            def post(self, url: str, json=None, **kwargs):
                sent_payloads.append(json or {})
                return FakeResponse(url, json_data={"messageId": "1"})

        monkeypatch.delenv("SENDER_EMAIL", raising=False)
        monkeypatch.setenv("SMTP_USER", "sender@example.com")
        monkeypatch.setenv("BREVO_API_KEY", "brevo-key")
        monkeypatch.delenv("TO_EMAIL", raising=False)

        brevo = BrevoClient(session=FakeBrevoSession())
        brevo.send([], now)
        assert sent_payloads[0]["sender"]["email"] == "sender@example.com"
        assert sent_payloads[0]["to"] == [{"email": "dheeraj8428@gmail.com"}]

        monkeypatch.setenv("TO_EMAIL", "dest@gmail.com")
        brevo.send([], now)
        assert sent_payloads[1]["to"] == [{"email": "dest@gmail.com"}]

    def test_search_board_fallback_jobs_filters_and_parses_time_range(self, tmp_path) -> None:
        now = datetime(2026, 12, 17, 10, 0, tzinfo=IST)
        store = StateStore(tmp_path / "state.json")
        store.load()

        tavily_session = FakeTavilySession(
            {
                "linkedin.com/jobs/view": [
                    {
                        "url": "https://www.linkedin.com/jobs/view/9001",
                        "title": "Globant hiring Power BI Developer in Bengaluru, India - LinkedIn",
                        "content": "Globant requires 3-5 years in Power BI.",
                        "published_date": None,
                    },
                    {
                        "url": "https://www.naukri.com/job-listings-data-analyst-otherco-99",
                        "title": "OtherCo hiring Data Analyst in Mumbai",
                        "content": "Mumbai location, 2 days ago",
                    },
                ]
            }
        )
        tavily = TavilyClient(budget=3, state_store=store, session=tavily_session, api_key="test")
        jobs = search_board_fallback_jobs("Globant", tavily, now)
        assert tavily_session.calls[0]["time_range"] == "week"
        assert tavily_session.calls[0]["query"] == "Globant careers job opening"
        assert len(jobs) == 1
        assert jobs[0]["title"] == "Power BI Developer"
        assert jobs[0]["location"] == "Bangalore"
        assert jobs[0]["source_board"] == "linkedin"
        assert jobs[0]["within_week_hint"] is True
        assert jobs[0]["experience"] == "3-5 years"

    def test_openai_job_classifier_enforces_schema_threshold_and_no_temperature(self) -> None:
        class FakeClassifierClient:
            def __init__(self, payload: dict):
                self.payload = payload
                self.calls: list[dict] = []
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            def _create(self, **kwargs):
                self.calls.append(kwargs)
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(self.payload)))]
                )

        # Unconventional title classified as Priority 1 from JD
        client_ok = FakeClassifierClient(
            {
                "include": True,
                "priority": "Priority 1",
                "relevance_score": 88,
                "experience_level": "6-8 years",
                "location_clean": "Bengaluru",
                "work_mode": "Hybrid",
                "reason": "Heavy Power BI, DAX, and semantic modelling responsibilities.",
            }
        )
        classifier = OpenAIJobClassifier(model="gpt-6-luna", client=client_ok)
        res = classifier.classify_job(
            "Quantiphi",
            {
                "title": "Data Solutions Consultant",
                "location": "Bengaluru",
                "url": "https://quantiphi.com/jobs/1",
                "description": "Build Power BI dashboards, DAX measures, and RLS semantic models.",
            },
        )
        assert res["include"] is True
        assert res["priority"] == "Priority 1"
        assert res["relevance_score"] == 88
        assert "temperature" not in client_ok.calls[0]
        assert client_ok.calls[0]["response_format"]["type"] == "json_schema"

        # Score < 55 must be excluded even if model returned include=True
        client_low = FakeClassifierClient(
            {
                "include": True,
                "priority": "Priority 3",
                "relevance_score": 48,
                "experience_level": "5+ years",
                "location_clean": "Pune",
                "work_mode": "Hybrid",
                "reason": "Mostly DevOps with minor ETL mention.",
            }
        )
        res_low = OpenAIJobClassifier(model="gpt-6-luna", client=client_low).classify_job(
            "Endava", {"title": "DevOps Engineer", "location": "Pune", "url": "https://endava.com/1"}
        )
        assert res_low["include"] is False

    def test_fetch_job_description_reads_smartrecruiters_and_workday_details(self) -> None:
        http = HttpClient(
            session=FakeHttpSession(
                {
                    "https://api.smartrecruiters.com/v1/companies/Co/postings/1": FakeResponse(
                        "https://api.smartrecruiters.com/v1/companies/Co/postings/1",
                        json_data={
                            "jobAd": {
                                "sections": {
                                    "jobDescription": {
                                        "title": "Job Description",
                                        "text": "<p>Build Power BI semantic models and DAX reports.</p>",
                                    }
                                }
                            }
                        },
                    ),
                    "https://co.wd5.myworkdayjobs.com/wday/cxs/co/Site/job/1": FakeResponse(
                        "https://co.wd5.myworkdayjobs.com/wday/cxs/co/Site/job/1",
                        json_data={
                            "jobPostingInfo": {
                                "jobDescription": "<p>Snowflake, dbt, and Microsoft Fabric Lakehouse.</p>"
                            }
                        },
                    ),
                }
            )
        )
        sr_desc = fetch_job_description(
            {
                "description": "",
                "detail_url": "https://api.smartrecruiters.com/v1/companies/Co/postings/1",
                "detail_kind": "smartrecruiters",
            },
            http,
        )
        assert "Power BI semantic models" in sr_desc

        wd_desc = fetch_job_description(
            {
                "description": "",
                "detail_url": "https://co.wd5.myworkdayjobs.com/wday/cxs/co/Site/job/1",
                "detail_kind": "workday",
            },
            http,
        )
        assert "Microsoft Fabric Lakehouse" in wd_desc

    def test_brevo_client_logs_acceptance_delivery_retries_soft_bounce_and_fails_on_bounce(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = datetime(2026, 12, 17, 9, 0, tzinfo=IST)
        monkeypatch.setenv("SENDER_EMAIL", "interviewvault.2026@gmail.com")
        monkeypatch.setenv("TO_EMAIL", "dheeraj8428@gmail.com")
        monkeypatch.setenv("BREVO_API_KEY", "secret-brevo-value")

        class FakeDeliverySession:
            def __init__(self, events_seq: list[list[dict]], post_ok: bool = True):
                self.events_seq = list(events_seq)
                self.post_ok = post_ok
                self.post_count = 0

            def post(self, url: str, json=None, **kwargs):
                self.post_count += 1
                if not self.post_ok:
                    return FakeResponse(url, text='{"message":"unauthorized"}', ok=False, status_code=401)
                return FakeResponse(url, json_data={"messageId": f"<msg-{self.post_count}>"}, status_code=201)

            def get(self, url: str, **kwargs):
                evs = self.events_seq.pop(0) if self.events_seq else []
                return FakeResponse(url, json_data={"events": evs})

        # Case 1: Soft bounce on attempt 1 -> automatic retry -> delivered!
        logs_retry: list[str] = []
        sess_retry = FakeDeliverySession(
            events_seq=[
                [{"event": "softBounces", "reason": "550-5.7.26 DMARC transient"}],
                [{"event": "delivered"}],
            ]
        )
        res = BrevoClient(session=sess_retry).send(
            [], now, logger=logs_retry.append, delivery_wait_seconds=0
        )
        assert res["delivery_status"] == "delivered"
        assert sess_retry.post_count == 2
        joined = "\n".join(logs_retry)
        assert "EMAIL_SEND_START" in joined
        assert "EMAIL_ACCEPTED" in joined
        assert "EMAIL_SOFT_BOUNCE_RETRY" in joined
        assert "EMAIL_DELIVERED" in joined
        assert "secret-brevo-value" not in joined

        # Case 2: Persistent soft bounce fails visibly (raises RuntimeError)
        sess_fail = FakeDeliverySession(
            events_seq=[
                [{"event": "softBounces", "reason": "550 DMARC reject"}],
                [{"event": "softBounces", "reason": "550 DMARC reject"}],
            ]
        )
        logs_fail: list[str] = []
        with pytest.raises(RuntimeError, match="softBounces"):
            BrevoClient(session=sess_fail).send(
                [], now, logger=logs_fail.append, delivery_wait_seconds=0
            )
        assert "EMAIL_DELIVERY_FAILED" in "\n".join(logs_fail)

        # Case 3: HTTP 401 logs EMAIL_HTTP_ERROR and raises without exposing key
        logs_401: list[str] = []
        with pytest.raises(RuntimeError, match="HTTP 401"):
            BrevoClient(session=FakeDeliverySession([], post_ok=False)).send(
                [], now, logger=logs_401.append, delivery_wait_seconds=0
            )
        assert "EMAIL_HTTP_ERROR: status=401" in "\n".join(logs_401)
        assert "secret-brevo-value" not in "\n".join(logs_401)
