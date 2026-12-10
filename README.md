# Hiring Radar

Finds **every company hiring** for a job title (and its lookalikes) in a location, scores them, finds the **right decision maker**, and logs them in a Google Sheet. Run it daily: companies already in the Sheet are never added again. Emails are found later, only for the rows you tick.

Hiring is a buying signal. A company hiring 3 SDRs is about to spend on pipeline. A company hiring 5 engineers might need a recruiter. Change the titles in `config.yaml` and the same tool works for sales teams, agencies and recruiters.

## Two stages

```
STAGE 1  python radar.py            (daily)
  LinkedIn public jobs ─┐
  Lever/Greenhouse/Ashby ├─▶ merge by company ─▶ skip if already in Sheet ─▶ LLM qualify ─▶ score
  YC hiring (optional) ──┘                                                     ─▶ persona waterfall ─▶ Sheet
                                                                                  (primary + backup)
STAGE 2  python enrich.py           (when you want emails)
  rows with "Find email" ticked ─▶ email waterfall ─▶ Email + confidence written back, box unticked
```

| File | Job |
|---|---|
| `config.yaml` | What to search: location, title families, sources, personas, min score. **Edit this, not the code.** |
| `radar.py` | Stage 1 runner |
| `enrich.py` | Stage 2 runner |
| `radar/sources/linkedin_apify.py` | LinkedIn jobs via the Apify actor `curious_coder/linkedin-jobs-scraper` (default, fast, ~$1 per 1,000 jobs). Also brings company size, website and the job poster |
| `radar/sources/linkedin.py` | LinkedIn's public job search called directly (free, slow fallback: `linkedin_mode: guest`) |
| `radar/sources/ats.py` | Lever / Greenhouse / Ashby public job APIs, discovered via Google |
| `radar/sources/yc.py` | YC companies marked hiring (off by default) |
| `radar/qualify.py` | LLM reads the job description (or homepage): B2B? sales-led? staffing firm? size? |
| `radar/scoring.py` | Intent (40) + Fit (40) + Reachability (20) = score out of 100 |
| `radar/contacts.py` | Persona waterfall: picks who to contact by company size, saves primary + backup |
| `radar/emails.py` | Email waterfall: Hunter → Apollo → pattern learned from the web → verified guesses |
| `radar/store.py` | Google Sheet or CSV. Also the dedupe memory (Leads + Skipped tabs) |

## Setup

```
python -m venv .venv
.venv\Scripts\activate            # Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # then fill in keys
python -m unittest -v             # 11 offline tests, should all pass
```

Keys (`.env`):

| Key | Needed for | Required? |
|---|---|---|
| `SERPER_API_KEY` | Google search: ATS discovery, decision makers, websites | Yes |
| `APIFY_TOKEN` | LinkedIn jobs via Apify (`linkedin_mode: apify`, the default) | Yes, unless you switch to `guest` |
| `LLM_PROVIDER` + `GROQ_API_KEY` (or OpenRouter / Gemini) | Qualifying companies (without it, unknowns get half points). Groq's free tier needs no prepayment | Recommended |
| `HUNTER_API_KEY` | Email finder + verifier in stage 2 | Optional |
| `APOLLO_API_KEY` | Email match in stage 2 | Optional |
| `GOOGLE_SHEET_ID` + `credentials.json` | Sheet instead of CSV. Required for daily GitHub runs | Optional locally |

Google Sheet setup: Google Cloud Console → new project → enable Sheets API + Drive API → Service account → Keys → JSON → save as `credentials.json`. Share your Sheet with the service account's `client_email` as Editor. Put the Sheet ID (between `/d/` and `/edit` in its URL) in `.env`. The tool creates the `Leads` tab (with a tick-box column) and a `Skipped` tab itself.

## Run

```
python radar.py --max-companies 10     # cheap first test
python radar.py                        # full backfill (posted_within_days from config.yaml)
python radar.py --days 1               # daily: only jobs from the last 24h
python enrich.py                       # emails for ticked rows
```

## Run it daily for free

`.github/workflows/daily.yml` runs stage 1 at 8:00 AM IST. `.github/workflows/enrich.yml` runs stage 2 every 3 hours (and from the Actions tab whenever you like). Add repo secrets: `SERPER_API_KEY`, `APIFY_TOKEN`, `GROQ_API_KEY`, `HUNTER_API_KEY`, `APOLLO_API_KEY`, `GOOGLE_SHEET_ID`, `GOOGLE_CREDENTIALS_JSON` (paste the whole JSON).

## Honest limits

- LinkedIn search caps at ~1,000 results per title, with Apify or without. Apify costs money per job (check the actor's Pricing tab). The free `guest` mode waits 2 to 4 seconds between pages, so a backfill can take an hour.
- Decision makers come from Google's index of public LinkedIn profiles. Glance at each before reaching out.
- Emails marked `guess` or `catch-all` are unconfirmed. Only `verified` is safe for volume sending.
- Not built yet: Keka careers pages, a "hiring surge" alert for companies already in the Sheet, and a morning email digest.
