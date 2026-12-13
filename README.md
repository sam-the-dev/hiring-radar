# Hiring Radar

Hiring Radar finds companies that are hiring for a job title you choose, in cities you choose. It checks whether each company would be a good customer for what you sell, finds the right person to contact, and adds the company to a Google Sheet. It runs by itself every morning and only adds companies it has not seen before.

It works for any industry. A job post is a buying signal: a company hiring three salespeople is about to spend on sales, a company hiring five engineers might need a recruiter, a company hiring an accountant might need payroll software. You decide what the signal means by editing one file, `config.yaml`.

## How it works

```
every morning
  1. LinkedIn jobs (through Apify)   all jobs for your titles, in your cities, from the last 2 days
  2. Drop companies already in your Sheet (saved, skipped, or deleted by you)
  3. Free filters                    job title check, company size check
  4. AI check                        reads the company's LinkedIn About text and the job post:
                                     does it fit your offer? is it really the kind of job you track?
  5. Find people                     founders and senior leaders from the company's website (Apify)
  6. Score and save                  new rows in the Leads tab, rejected companies in the Skipped tab
```

A company is judged once. After that it is never looked at again, so you never pay twice and never see the same company twice.

## What you need

| Thing | What it is for | Cost |
|---|---|---|
| Apify account | Finds LinkedIn jobs and company people | About $1 per 1,000 jobs and $3 per 1,000 people. A daily run usually costs well under a dollar. |
| An AI key | Reads each company and rates the fit. Any OpenAI-compatible service works (OpenAI, Groq, OpenRouter) | About $0.0003 per company on a small model |
| Google account | The Google Sheet where leads live. The Sheet is also the tool's memory | Free |
| GitHub account | Runs the tool every morning | Free |
| Serper key (optional) | Finds a company's website when LinkedIn does not give one | Free credits at serper.dev |

## Set up

### 1. Get the code and install

```
git clone https://github.com/sam-the-dev/hiring-radar
cd hiring-radar
python -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Add your keys

Copy `.env.example` to `.env` and fill it in.

| Key | Where to get it |
|---|---|
| `APIFY_TOKEN` | apify.com, Settings, API and Integrations |
| `OPENAI_API_KEY` | platform.openai.com, API keys. For another service use `LLM_API_KEY` instead and change `llm` in `config.yaml` |
| `GOOGLE_SHEET_ID` | The part of your Sheet's URL between `/d/` and `/edit` |
| `SERPER_API_KEY` | serper.dev (optional) |

### 3. Set up the Google Sheet

1. Go to console.cloud.google.com and create a project.
2. Turn on the Google Sheets API and the Google Drive API.
3. Create a service account, then open it, go to Keys, add a JSON key, and save the file as `credentials.json` in the project folder.
4. Create an empty Google Sheet. Click Share and share it with the service account's `client_email` (it is inside `credentials.json`) as Editor.
5. Put the Sheet ID in `.env`.

The tool creates the `Leads` and `Skipped` tabs and a hidden `_known` tab on its first run. You do not need to add anything.

### 4. Make it yours

Open `config.yaml`. This is the only file you need to edit. Four blocks matter.

**What to search** (`locations`, `search_families`, `title_families`). Write cities the way LinkedIn shows them, for example `Austin, Texas, United States`. A title family is a group of lookalike job titles. Put the families you want in `search_families`.

**Who is a good lead** (`my_offer`, `ideal_customer`, `skip_if`, `job_must_be`). Write these four blocks in plain English. The AI reads them as its instructions.

| Block | Answers | Example for a recruiting agency |
|---|---|---|
| `my_offer` | What do I sell? | We place software engineers at growing companies. |
| `ideal_customer` | Who is a great customer? | Companies of 20 to 300 people with no in-house recruiter that hire several engineers. Strongest: funded startups. Poor: companies that never hire engineers. |
| `skip_if` | Who do I always reject? | Other recruiting or staffing firms. Companies hiring only interns. |
| `job_must_be` | What counts as a real signal? | A software engineering job at the company itself, not a job posted for a client. |

For that example, `search_families` would point to a family of engineer titles, and you would change who to contact (see below) so that talent and HR people score high instead of zero.

**Size and cut-offs** (`company_size`, `min_gtm_fit`, `min_score`). Companies outside your size range are skipped before any AI cost. The AI rates fit from 0 to 10, and anything below `min_gtm_fit` is skipped.

**Who to contact** (`persona_brackets`, `persona_keywords`, `reach_points`). `persona_keywords` puts a person's job title into a group, such as founder or head of sales. `persona_brackets` says which group to prefer for a company of a given size. `reach_points` says how many points each group earns, and a group with 0 points is never chosen as the contact.

### 5. Try it

```
python -m unittest                   # all tests should pass (no keys needed)
python radar.py --max-companies 10   # cheap test: 25 jobs per search, stops after 10 new companies
python radar.py                      # full run, using posted_within_days from config.yaml (use 30 for the first run)
```

Open the Sheet and read the first rows. If the companies are wrong, change the four "who is a good lead" blocks and run again. A company you already saw is not judged again, so to retest from scratch use a fresh Sheet.

### 6. Run it every morning for free

The file `.github/workflows/daily.yml` runs the tool every day at 8:00 AM India time. In your GitHub repository go to Settings, Secrets and variables, Actions, and add these secrets: `APIFY_TOKEN`, `OPENAI_API_KEY`, `GOOGLE_SHEET_ID`, `GOOGLE_CREDENTIALS_JSON` (paste the whole contents of `credentials.json`), and `SERPER_API_KEY` if you use it. To change the time, edit the `cron` line (it uses UTC). You can also start a run from the Actions tab at any time.

If a run fails, it turns red and GitHub emails you. See "When something goes wrong" below.

## Reading your Sheet

**Leads tab.** One row per company. New companies are added in batches, best first within each batch of 20. Key columns:

| Column | Meaning |
|---|---|
| Score | Intent + Fit + Reach, out of 100 |
| Intent | 0 to 40. How many jobs the company has open, and how fresh they are |
| Fit | 0 to 40. The AI's 0 to 10 rating times 3, plus 10 if the company size is in range |
| Reach | 0 to 20. Points for the role of the Primary contact: founder or CEO 20, head of sales or growth 18, a sales manager or revenue-operations person 14, anyone else 8, HR or recruiter or no contact 0, plus 2 for a backup |
| GTM fit | The AI's 0 to 10 rating |
| Where I can help | One concrete idea tied to the job post |
| Primary and Backup | The people to contact, with title and LinkedIn link |
| Job poster | The person who posted the job on LinkedIn, when LinkedIn shows them |

A lead without a contact is still saved. Reach only affects ranking.

**Skipped tab.** Every company that was rejected, with the reason. This is how the tool avoids paying to judge the same company twice. Read it now and then: if good companies show up, loosen `min_gtm_fit` or your `skip_if` rules.

**Your layout is safe.** Move columns, hide them, sort, filter, or add your own columns. The tool writes by column name and never changes your layout.

**Deleting a row is safe.** The tool remembers every company it has ever saved in a hidden tab called `_known`, so a company you delete never comes back. To let a company be judged again, remove its key from the `_known` tab (and from `Skipped` if it is there).

## When something goes wrong

A failed run still saves everything it finished. Companies that were not judged are tried again on the next run, and the daily window of 2 days gives them one more chance.

| Message in the log | What it means | What to do |
|---|---|---|
| `Apify failed` | Apify is down, out of credit, or the token is wrong | Check your Apify account and token |
| `Apify finished but returned 0 rows` | LinkedIn changed its search pages | Open the actor on apify.com and check for an update |
| `AI unavailable` | The AI key was rejected or the account has no credit | Check the key and your balance |
| `AI gave no answer` | One AI call failed | Nothing. The company is tried again next run |
| `Decision-maker lookup failed` | The people lookup failed | Leads are still saved, with blank contacts |
| `Google Sheet unavailable` | The Sheet is not shared with the service account, or the ID is wrong | Share it as Editor with the `client_email` |

## Honest limits

- LinkedIn returns at most about 1,000 jobs per search.
- People come from a business-contact database, not live LinkedIn. A person may have changed jobs. Open the LinkedIn link and check before you write to them.
- A company is rated once, when it first appears. If it posts more jobs later, the row does not update.
- The AI rating is a judgement from short text. It is a good first filter, not a final decision. Skim the Skipped tab now and then.
- Scraping LinkedIn is against LinkedIn's terms. This tool never logs in to LinkedIn and uses Apify's public-page scrapers, but you are responsible for how you use the data.

## Files

| File | What it does |
|---|---|
| `config.yaml` | Everything you change |
| `radar.py` | The runner. Run this |
| `radar/jobs.py` | LinkedIn jobs through Apify |
| `radar/qualify.py` | Builds the text, asks the AI, reads the answer |
| `radar/contacts.py` | Finds founders and leaders for each company's domain |
| `radar/scoring.py` | Intent, Fit and Reach points |
| `radar/store.py` | The Google Sheet: leads, skipped, and the `_known` memory |
| `radar/apify.py`, `radar/http.py`, `radar/search.py` | Small helpers for Apify, web requests and Serper |
| `tests/test_core.py` | Offline tests. Run `python -m unittest` |
