# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Start the server (daily use)
uvicorn main:app --reload --port 8000

# One-time setup
pip install -r requirements.txt
python seed_companies.py      # rate companies with AI, seeds companies table
python save_session.py        # open browser, log in to LinkedIn, press Enter to save cookies

# Debug a single job scrape
python dbg.py
```

## Architecture

This is a **FastAPI + SeleniumBase + Cerebras AI** pipeline:

```
LinkedIn (Selenium) → jobs.db (SQLite) → Cerebras AI → PDF (ReportLab)
```

**Request flow for a scrape:**
1. `POST /scrape` → spawns `run_scrape()` in a background thread (`scraper.py`)
2. Scraper uses SeleniumBase (undetected Chrome) with saved LinkedIn cookies
3. Collects job cards via BeautifulSoup, then opens each job page to grab the full JD
4. Scores and saves each job to `jobs` table in `jobs.db`
5. Frontend polls `GET /status` to watch progress, then `GET /jobs` to render results

**Request flow for resume generation:**
1. `POST /resume/{job_id}` → `generate_resume_for_job()` in `tailor.py`
2. Loads `profile.json` (user's base resume) + job's JD from DB
3. Sends to Cerebras (`gpt-oss-120b`) with a system prompt including section rules (strict/flexible)
4. Parses AI JSON response → renders PDF via ReportLab → saves to `resumes/`

**JD parsing** (`GET /jobs/{job_id}/parsed`): separate Cerebras call to structure the JD into sections; cached in-memory per server session in `_parsed_cache`.

## Key Files

- [profile.json](profile.json) — **Edit this with your real resume data.** The AI rewrites it against each JD.
- [companies.json](companies.json) — Company tier/type ratings. Re-run `seed_companies.py` after editing.
- [linkedin_cookies.json](linkedin_cookies.json) — LinkedIn session. Re-run `save_session.py` if scraping breaks.
- [scraper_additions.py](scraper_additions.py) — Contains `scrape_single_job()` which needs to be merged into `scraper.py` for `POST /scrape/url` to work.
- [static/index.html](static/index.html) — Entire frontend (single file, vanilla JS).

## Scoring System

Jobs are ranked 0–130 points total:

| Factor | Max |
|---|---|
| Skill match (% of user skills found in JD) | 40 |
| Company tier (Tier1=40, Tier2=25, Tier3=5) | 40 |
| Recency (minutes/hours ago) | 30 |
| Experience match | 20 |

## Scraper Notes

- `detail_mode="fast"` (default): opens each job URL directly and grabs JD from page source. More reliable than the search-pane approach.
- `_jd_text_from_soup()` has a layered extraction strategy: `data-testid="expandable-text-box"` → class-based selectors → "About the job" text search.
- `_fetch_job_detail_api()` tries LinkedIn's internal Voyager API (`/voyager/api/jobs/jobPostings/{id}`) using the browser's JSESSIONID cookie — fastest when it works.
- LinkedIn bot detection: always use `sb.driver.get()` for navigation, never `sb.open()`. Human-like scrolls are inserted before reading pages.
- The scraper runs in a non-headless Chrome window (`headless=False`) — this is intentional to avoid bot detection.

## Environment

Requires `CEREBRAS_API_KEY` in `.env`. The `openai` Python package is used as the client pointed at `https://api.cerebras.ai/v1`.
