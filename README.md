# LinkedIn Job Agent

Scrape → Score → Tailor Resume → Apply.

## Project Structure

```
job-agent/
├── main.py              ← FastAPI backend (run this)
├── scraper.py           ← SeleniumBase scraper + scoring
├── tailor.py            ← AI resume rewriter + PDF generator
├── database.py          ← SQLite setup and helpers
├── seed_companies.py    ← One-time: rate companies with AI
├── save_session.py      ← One-time: save LinkedIn cookies
├── profile.json         ← YOUR resume data (edit this)
├── requirements.txt
├── resumes/             ← Generated PDFs land here
└── static/
    └── index.html       ← The UI
```

## Setup (one time)

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Create .env with your Cerebras API key
echo "CEREBRAS_API_KEY=your_key_here" > .env

# 3. Fill in your resume data
# Edit profile.json with your real experience, skills, education

# 4. Rate companies (seeds the DB once)
python seed_companies.py

# 5. Save your LinkedIn session
python save_session.py
# → A browser will open. Log in to LinkedIn manually, then press Enter.
```

## Daily Use

```bash
# Start the server
uvicorn main:app --reload --port 8000

# Open in browser
http://127.0.0.1:8000
```

1. Set your filters (keywords, location, experience, skills)
2. Hit **Find Jobs** — scraper runs in background
3. Watch jobs appear ranked by match score
4. Click **Generate Resume** on any job
5. Download the tailored PDF and hit Apply

At the end of the day, hit **Reset DB** to wipe jobs and start fresh tomorrow.

## How Scoring Works

| Factor          | Max Points |
|----------------|-----------|
| Skill match    | 40         |
| Company tier   | 40         |
| Recency        | 30         |
| Experience match | 20       |

- **Tier 1** (FAANG/top product): 40 pts
- **Tier 2** (strong mid-tier): 25 pts  
- **Tier 3** (IT services): 5 pts

## Notes

- LinkedIn may block scrapers. If it fails, re-run `save_session.py` to refresh cookies.
- Keep scraping volume low (one run per day, past 24 hours) to avoid account flags.
- Add more companies to `seed_companies.py` COMPANIES list and re-run anytime.
