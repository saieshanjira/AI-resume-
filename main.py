"""
main.py — FastAPI backend for LinkedIn Job Agent.
Run: uvicorn main:app --reload --port 8000
"""

import os
import json
import re
import threading
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from dotenv import load_dotenv

load_dotenv()

from ai_client import chat_complete

_PARSE_PROMPT = """You are a job description parser. Extract the key info from this LinkedIn JD and return ONLY valid JSON, no markdown, no extra text.

Return exactly this structure:
{
  "role_summary": "1-2 sentence summary of the role",
  "experience_required": "e.g. 3-5 years, or Senior, or Fresher",
  "location": "city/remote/hybrid info from JD",
  "employment_type": "Full-time / Contract / Part-time etc",
  "key_skills": ["skill1", "skill2"],
  "responsibilities": ["bullet1", "bullet2"],
  "requirements": ["req1", "req2"],
  "nice_to_have": ["thing1", "thing2"],
  "perks_and_benefits": ["perk1", "perk2"],
  "about_company": "1-2 sentences about the company if mentioned"
}

If a field has no data, use null for strings or [] for arrays. Keep bullets concise."""

# cache so re-opening same pane doesn't re-call the API
_parsed_cache: dict = {}

from database import init_db, reset_jobs, get_all_jobs, get_job_by_id, seed_companies_from_json
from scraper import run_scrape, get_state
from tailor import generate_resume_for_job
from pipeline import add_to_pipeline, get_pipeline_state, stop_pipeline, reset_pipeline

# ── Init ─────────────────────────────────────────────────────────
init_db()

if os.path.exists("companies.json"):
    try:
        seed_companies_from_json("companies.json")
    except Exception:
        pass

app = FastAPI(title="LinkedIn Job Agent", version="1.0")
app.mount("/static", StaticFiles(directory="static"), name="static")


# ── Request models ────────────────────────────────────────────────
class ScrapeRequest(BaseModel):
    keywords:    str
    location:    str       = "India"
    experience:  str       = "mid-senior"
    date_posted: str       = "past 24 hours"
    work_type:   str       = "any"
    skills:      List[str] = []
    max_jobs:    int       = 10
    max_pages:   int       = 1


class ScrapeUrlRequest(BaseModel):
    url:    str
    skills: List[str] = []


class GenerateRequest(BaseModel):
    rules:           Dict[str, str]      = {}
    custom_sections: List[Dict[str, Any]] = []


class PipelineAddRequest(BaseModel):
    url:    str
    skills: List[str] = []


# ── Helpers ───────────────────────────────────────────────────────
def _safe_parse_json(raw: str) -> dict:
    """Robustly extract JSON from model output regardless of fencing or preamble."""
    raw = re.sub(r"```(?:json)?", "", raw).strip().rstrip("`").strip()
    start = raw.find("{")
    end   = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        raw = raw[start:end+1]
    return json.loads(raw)


# ── Routes ───────────────────────────────────────────────────────

@app.get("/")
def index():
    return FileResponse("static/index.html")


# ── Profile (Resume Builder data) ─────────────────────────────────
PROFILE_PATH = os.path.join(os.path.dirname(__file__), "profile.json")


@app.get("/profile")
def get_profile():
    """Return the user's structured resume profile."""
    if not os.path.exists(PROFILE_PATH):
        return {"name": "", "contact": {}, "sections": []}
    with open(PROFILE_PATH, encoding="utf-8") as f:
        return json.load(f)


@app.post("/profile")
def save_profile(profile: Dict[str, Any]):
    """Persist the user's structured resume profile to profile.json."""
    with open(PROFILE_PATH, "w", encoding="utf-8") as f:
        json.dump(profile, f, indent=2, ensure_ascii=False)
    return {"status": "saved", "sections": len(profile.get("sections", []))}


@app.post("/profile/preview", response_class=HTMLResponse)
def preview_profile(profile: Dict[str, Any] = None):
    """Return clean resume HTML for the in-app live preview (no AI, no job)."""
    from resume_html import build_resume_html
    from tailor import load_profile
    if not profile or not profile.get("sections"):
        profile = load_profile()
    return build_resume_html(profile)


@app.post("/profile/download")
def download_profile_pdf(profile: Dict[str, Any] = None):
    """
    Render the user's resume profile to a clean PDF (HTML -> Chrome print-to-PDF,
    ReportLab fallback) and return it as a download.
    """
    from resume_html import build_resume_html, html_to_pdf
    from tailor import render_profile_pdf, load_profile
    import re as _re
    from datetime import datetime as _dt

    if not profile or not profile.get("sections"):
        profile = load_profile()

    safe_name = _re.sub(r"[^\w\-]", "_", profile.get("name", "resume"))[:40] or "resume"
    filename = f"{safe_name}_{_dt.now().strftime('%Y%m%d_%H%M%S')}.pdf"
    path = os.path.join("resumes", filename)
    os.makedirs("resumes", exist_ok=True)

    try:
        html = build_resume_html(profile)
        html_to_pdf(html, path)
    except Exception:
        try:
            render_profile_pdf(profile, path)  # ReportLab fallback
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Could not render resume: {e}")

    return FileResponse(path, media_type="application/pdf", filename=filename)


@app.post("/scrape")
def start_scrape(req: ScrapeRequest):
    state = get_state()
    if state["running"]:
        raise HTTPException(status_code=409, detail="Scrape already in progress")

    filters = {
        "keywords":    req.keywords,
        "location":    req.location,
        "experience":  req.experience,
        "date_posted": req.date_posted,
        "work_type":   req.work_type,
        "max_jobs":    req.max_jobs,
        "max_pages":   req.max_pages,
        "detail_mode": "fast",
    }

    t = threading.Thread(target=run_scrape, args=(filters, req.skills), daemon=True)
    t.start()
    return {"status": "started"}


@app.post("/scrape/url")
def scrape_by_url(req: ScrapeUrlRequest):
    """
    Scrape a single LinkedIn job by direct URL.
    Runs in the same process (blocking) since it's a single page — usually 10-20s.
    """
    try:
        from scraper import scrape_single_job
    except ImportError:
        raise HTTPException(
            status_code=501,
            detail="scrape_single_job not yet implemented in scraper.py — see scraper_additions.py"
        )
    try:
        job = scrape_single_job(req.url, req.skills)
        if not job:
            raise HTTPException(status_code=422, detail="Could not extract job details from that URL")
        return job
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/status")
def scrape_status():
    return get_state()


@app.get("/jobs")
def list_jobs():
    jobs = get_all_jobs()
    for j in jobs:
        jd = j.get("jd_text", "")
        j["jd_preview"] = jd[:300] + "..." if len(jd) > 300 else jd
        j.pop("jd_text", None)
    return jobs


@app.get("/jobs/{job_id}")
def get_job(job_id: int):
    job = get_job_by_id(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.get("/jobs/{job_id}/parsed")
def parse_job(job_id: int):
    """Parse JD into structured sections using Cerebras. Cached per session."""
    if job_id in _parsed_cache:
        return _parsed_cache[job_id]

    job = get_job_by_id(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    jd = job.get("jd_text") or ""
    if not jd.strip():
        raise HTTPException(status_code=422, detail="No JD text available for this job")

    try:
        raw = chat_complete(
            system_prompt=_PARSE_PROMPT,
            user_prompt=f"Parse this job description:\n\n{jd[:5000]}",
            max_tokens=1000,
            temperature=0,
        )
        parsed = _safe_parse_json(raw)
        _parsed_cache[job_id] = parsed
        return parsed
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=500, detail=f"AI returned invalid JSON: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/resume/{job_id}")
def generate_resume(job_id: int, req: GenerateRequest = None):
    """
    Generate a tailored resume PDF for the given job.
    Accepts optional rules and custom_sections from the AI Rules + My Sections tabs.
    """
    rules           = req.rules if req else {}
    custom_sections = req.custom_sections if req else []
    try:
        result = generate_resume_for_job(job_id, rules=rules, custom_sections=custom_sections)
        return result
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/reset-state")
def reset_state():
    from scraper import _update
    _update(running=False, status="idle", error=None)
    return {"status": "ok", "message": "Scraper state reset to idle"}


@app.get("/resume/download/{filename}")
def download_resume(filename: str):
    filename = os.path.basename(filename)
    path = os.path.join("resumes", filename)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="PDF not found")
    return FileResponse(path, media_type="application/pdf", filename=filename)


@app.post("/reset")
def reset():
    reset_jobs()
    _parsed_cache.clear()
    return {"status": "reset", "message": "Jobs table cleared. Ready for a fresh run."}


# ── Pipeline Routes ───────────────────────────────────────────────

@app.post("/pipeline/add")
def pipeline_add(req: PipelineAddRequest):
    """Add a URL to the continuous scraping pipeline."""
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")
    if "linkedin.com" not in url:
        raise HTTPException(status_code=400, detail="URL must be a LinkedIn job link")
    add_to_pipeline(url, req.skills)
    return {"status": "queued", "url": url, "queue_size": len(get_pipeline_state()["queue"])}


@app.get("/pipeline/status")
def pipeline_status():
    """Get pipeline state: queue, current job, completed jobs."""
    return get_pipeline_state()


@app.post("/pipeline/stop")
def pipeline_stop():
    """Stop the pipeline after current job finishes (browser closes)."""
    stop_pipeline()
    return {"status": "stopping"}


@app.post("/pipeline/reset")
def pipeline_reset():
    """Clear pipeline queue and history."""
    reset_pipeline()
    return {"status": "reset"}


@app.post("/prompt/preview")
def prompt_preview(body: Dict[str, Any] = None):
    """
    Return the exact system + user prompt that will be sent to the AI.
    Body: { "rules": {section_id: level}, "job_id": optional int }
    """
    from tailor import load_profile, build_prompt_preview
    body = body or {}
    rules = body.get("rules", {})
    job = None
    if body.get("job_id"):
        job = get_job_by_id(int(body["job_id"]))
    try:
        profile = load_profile()
    except FileNotFoundError:
        profile = {"name": "", "contact": {}, "sections": []}
    return build_prompt_preview(profile, rules, job)


@app.get("/health")
def health():
    return {"status": "ok"}
