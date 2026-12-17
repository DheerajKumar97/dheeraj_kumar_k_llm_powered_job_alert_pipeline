# Job Alert Pipeline

Automated twice-daily job alert tool built with Python 3.12, GitHub Actions, Tavily Search, OpenAI (`gpt-6-luna`), and Brevo transactional email.

## Architecture

```mermaid
flowchart TD
  A["cron-job.org (07:10 and 22:10 IST)"] --> B["GitHub Actions workflow_dispatch"]
  B2["GitHub schedule backup (07:17 and 22:17 IST)"] --> B
  B --> C["companies.xlsm (macro-enabled template) + cached state.json"]
  C --> D["Free direct website/ATS probe + Tavily website fallback"]
  D --> E["Official job fetch (Greenhouse / Lever / Ashby / Workday / SmartRecruiters / JSON-LD)"]
  E --> F["7-day freshness + India pre-filter"]
  F --> G["Tavily LinkedIn/Naukri fallback (time_range=week) when official feed is empty"]
  G --> H["OpenAI gpt-6-luna: read full JD, score 0-100 (>=55), classify Priority 1/2/3"]
  H --> I["Brevo API v3: HTML table + populated macro-enabled companies.xlsm to Gmail"]
```

## Input & Output Workbook (`companies.xlsm`)

- **Single macro-enabled template**: [companies.xlsm](companies.xlsm) (sheet `companies`, 150 target companies) is read directly as input and populated in-place in memory (`keep_vba=True`) as the email attachment — preserving all VBA macros (`vbaProject.bin`), formatting, and exact 14 columns:
  `Company Name`, `Company Website Link`, `Company Job Post (Website) Link`, `Company Job Post LinkedIn Link`, `Company Job Post Naukri Link`, `Job Priority`, `Job Role`, `Job Posted Source`, `Job Location`, `Job Posted Date & Time (IST)`, `Posted Within 24 Hours`, `Official Company E-mail`, `Direct HR E-mail`, `Job Posted Hours`.
- **Intelligent OpenAI JD Classification (`gpt-6-luna`)**: Evaluates full job descriptions (not exact title matching alone) for an experienced BI & Data Analytics professional (~7 years experience), scoring relevance `0–100` (keeping `>= 55`) across **Priority 1 (BI & Reporting)**, **Priority 2 (Analytics Engineering)**, and **Priority 3 (Data Engineering)** roles in India or India-eligible Remote, with parallel HTTP probing and cached classifications in `state.json`.
- Set `ROLE_KEYWORDS` (comma-separated) in GitHub Repository Variables if you ever want an explicit keyword filter.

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
  - `TO_EMAIL` (optional; defaults to `dheeraj8428@gmail.com`)
- **Variables (optional)**:
  - `ROLE_KEYWORDS` (optional comma-separated keyword filter; unset = include all roles)
  - `OPENAI_MODEL` (defaults to `gpt-6-luna`)
  - `TAVILY_BUDGET` (defaults to `15`)

### 3. Exact-Time Trigger on `cron-job.org`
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
| Email says no qualifying jobs | Check `SKIP` lines in the Actions log; increase `TAVILY_BUDGET` or fill `Company Website Link` in `companies.xlsm`. |
