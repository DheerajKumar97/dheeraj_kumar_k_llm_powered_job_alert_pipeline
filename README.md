# Job Alert Pipeline

Automated twice-daily job alert tool built with Python 3.12, GitHub Actions, Tavily Search, OpenAI (`gpt-6-luna`), and Brevo transactional email.

## Architecture

```mermaid
flowchart TD
  A["cron-job.org (07:10 and 22:10 IST)"] --> B["GitHub Actions workflow_dispatch"]
  B2["GitHub schedule backup (07:17 and 22:17 IST)"] --> B
  B --> C["companies.csv (CSV or Excel) + cached state.json"]
  C --> D["Company profile discovery (website, careers, official/HR emails)"]
  D --> E["Official job fetch (Greenhouse / Lever / Ashby / Workday / SmartRecruiters / JSON-LD)"]
  E --> F["Filter: Priority 1-3 roles, Bangalore or Remote, <= 7 days (exact or date-only)"]
  F --> G["Tavily Search (LinkedIn/Naukri confirm or board fallback; budgeted & cached)"]
  G --> H["OpenAI gpt-6-luna (strict JSON schema: same opening?)"]
  H --> I["Sort by Priority 1 -> 2 -> 3, newest first within each tier"]
  I --> J["Brevo API v3: HTML table + CSV & Excel (.xlsx) attachments to Gmail"]
```

## Target Job Roles & Priority Order

When `ROLE_KEYWORDS` is unset, the pipeline filters and ranks roles in this exact priority order (newest posted time first within each tier):

- **Priority 1**: Power BI Developer, Tableau Developer, BI Engineer, Business Intelligence Engineer, Business Intelligence Analyst, Data Analyst, BI Analyst, Senior BI Analyst, SI BI Engineer, Senior BI Engineer
- **Priority 2**: Senior Analytics Engineer, Analytics Engineer, Snowflake Analytics Engineer, Snowflake BI Engineer, Databricks BI Engineer, Microsoft Fabric BI Engineer, Microsoft Fabric Engineer, Microsoft Fabric Analytics Engineer
- **Priority 3**: Senior Data Engineer, Data Engineer, Microsoft Fabric Data Engineer, Snowflake Data Engineer

Set `ROLE_KEYWORDS` (comma-separated) in GitHub Repository Variables to override this default role filter.

- **Official ATS & Fallback Sources**: Supports Greenhouse, Lever, Ashby, Workday CXS, SmartRecruiters, and `schema.org/JobPosting` JSON-LD, plus a `time_range="week"` LinkedIn/Naukri Tavily fallback when a company's career page returns 0 jobs.
- **Resilient Inclusion Rules**: Keeps verified official-website jobs even if not yet indexed on LinkedIn/Naukri (`Job Posted Source = Website`), accepts date-only postings (`(time not listed)`), and records `"Not publicly listed"` when no company email is published on the site.

## Output Columns (HTML Table, `.csv`, and `.xlsx` Attachments)

Every qualifying job includes:
- `Company Name`, `Company Website Link`, `Company Job Post (Website) Link`, `Company Job Post LinkedIn Link`, `Company Job Post Naukri Link`
- `Job Role`, `Role Priority`, `Job Experience`, `Job Posted Source`
- `Job Location`, `Job Posted Date & Time (IST)`, `Posted Within 24 Hours`
- `Official Company E-mail`, `Direct HR E-mail`, `Job Posted Hours`

## Setup

### 1. API Keys
1. **OpenAI**: Create an API key at `platform.openai.com` with prepaid credit. Uses `gpt-6-luna` by default (`gpt-4o-mini` is blocked).
2. **Tavily**: Sign up at `app.tavily.com` and copy your API key (free tier: 1,000 credits/month; default `TAVILY_BUDGET=15` per run).
3. **Brevo**: Verify your sender email, create an API key (under **SMTP & API**, not an SMTP password), and disable **Authorised IPs** blocking because GitHub Actions runners rotate IPs.

### 2. GitHub Repository & Secrets
Push this folder to a private GitHub repository on `main`, then open **Settings > Secrets and variables > Actions**:

- **Secrets**:
  - `OPENAI_API_KEY` (or `OPEN_API_KEY`)
  - `TAVILY_API_KEY`
  - `BREVO_API_KEY`
  - `SENDER_EMAIL` (or `SMTP_USER`, your verified Brevo sender)
  - `TO_EMAIL` (your Gmail address; can also be set in Variables)
- **Variables (optional)**:
  - `ROLE_KEYWORDS` (overrides default Priority 1–3 role filter when set)
  - `OPENAI_MODEL` (defaults to `gpt-6-luna`)
  - `TAVILY_BUDGET` (defaults to `15`)

### 3. Input List (`companies.csv`)
[companies.csv](companies.csv) currently holds 50 target companies. Both UTF-8 `.csv` and `.xlsx` workbooks (`Job Tracker` sheet) are supported if you edit in Excel. With 50 companies and `TAVILY_BUDGET=15`, initial website discovery caches progressively in `state.json` across runs (or you can pre-fill `website` in `companies.csv` or increase `TAVILY_BUDGET`).

### 4. Exact-Time Trigger on `cron-job.org`
Create a fine-grained GitHub PAT scoped to this repository with **Actions: Read and write**, then create two daily `Asia/Kolkata` jobs at `07:10` and `22:10`:

- **URL**: `https://api.github.com/repos/OWNER/REPO/actions/workflows/job-alert.yml/dispatches`
- **Method**: `POST`
- **Headers**:
  - `Authorization: Bearer YOUR_TOKEN`
  - `Accept: application/vnd.github+json`
- **Body**: `{"ref":"main"}`

Success is HTTP `204` (or `200`). Renew the token before it expires.

## Local Testing

```bash
pip install -r requirements.txt pytest
python -m pytest -v
```

## Troubleshooting

| Symptom | What to check |
| :--- | :--- |
| No **Run workflow** button | Ensure `.github/workflows/job-alert.yml` is on the `main` branch. |
| `401` from Brevo | Confirm you used a Brevo API key (not SMTP key) and disabled Authorised IPs blocking. |
| `401`, `403`, or `404` from `cron-job.org` | Check PAT expiry, repository scope, `Actions: Read and write` permission, and workflow filename. |
| Run succeeds, no email sent | Check logs for `Already sent for this slot`; use `workflow_dispatch` with `force=true` to test again. |
| Email says no qualifying jobs | Check `SKIP` lines in the Actions log; add `website`, `careers`, or `official_email` in `companies.csv` if discovery failed or Tavily budget ran out. |
