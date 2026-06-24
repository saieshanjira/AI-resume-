"""
pipeline.py — Continuous scraping pipeline.

Keeps a SINGLE browser session alive. URLs are queued and processed one-by-one
without the browser ever closing. New URLs can be added while a scrape is in progress.
"""

import json
import os
import re
import time
import threading
import traceback
from collections import deque
from bs4 import BeautifulSoup
from seleniumbase import SB

from database import get_conn, load_companies, save_job, log_action
from scraper import (
    score_skills, score_company, score_recency, score_exp,
    _load_cookies, _clean_job_url, _job_id_from_url,
    _jd_text_from_soup, _soup_text,
)

# ── Pipeline State ────────────────────────────────────────────────
_lock = threading.Lock()

_pipeline_state = {
    "running": False,           # is the pipeline worker thread alive
    "browser_alive": False,     # is the browser session active
    "current_url": None,        # URL currently being scraped
    "current_status": "idle",   # idle | scraping | waiting
    "queue": [],                # URLs waiting to be processed
    "completed": [],            # list of {url, job_id, title, company, status, error}
    "error": None,
}


def _match_company(name: str, companies_map: dict) -> dict:
    """
    Case-insensitive, partial company matching.
    Handles 'google' → 'Google', 'Microsoft Corporation' → 'Microsoft', etc.
    Returns {tier, type} or a tier-3 default.
    """
    if not name or name.strip().lower() in ("", "unknown", "unknown company"):
        return {"tier": 3, "type": "unknown"}

    clean = name.strip()
    # 1. exact match
    if clean in companies_map:
        return companies_map[clean]

    # 2. case-insensitive match
    lower_map = {k.lower(): v for k, v in companies_map.items()}
    if clean.lower() in lower_map:
        return lower_map[clean.lower()]

    # 3. partial match — company name contains or is contained in a known company
    name_lc = clean.lower()
    for known_lc, info in lower_map.items():
        if known_lc in name_lc or name_lc in known_lc:
            return info

    return {"tier": 3, "type": "unknown"}


def get_pipeline_state() -> dict:
    with _lock:
        return dict(_pipeline_state)


def _update_pipeline(**kw):
    with _lock:
        _pipeline_state.update(kw)


def _add_completed(entry: dict):
    with _lock:
        _pipeline_state["completed"].append(entry)


def _pop_queue() -> str | None:
    with _lock:
        q = _pipeline_state["queue"]
        if q:
            url = q.pop(0)
            _pipeline_state["current_url"] = url
            _pipeline_state["current_status"] = "scraping"
            return url
        _pipeline_state["current_url"] = None
        _pipeline_state["current_status"] = "waiting"
        return None


def _queue_size() -> int:
    with _lock:
        return len(_pipeline_state["queue"])


# ── Public API ────────────────────────────────────────────────────

def add_to_pipeline(url: str, user_skills: list = None):
    """Add a URL to the pipeline queue. Starts the worker if not running."""
    with _lock:
        _pipeline_state["queue"].append(url)
        _pipeline_state.setdefault("_skills", user_skills or [])
        if user_skills:
            _pipeline_state["_skills"] = user_skills

    # Start worker thread if not already running
    if not _pipeline_state["running"]:
        t = threading.Thread(target=_pipeline_worker, daemon=True)
        t.start()


def stop_pipeline():
    """Signal the pipeline to stop after current job finishes."""
    _update_pipeline(running=False)


def reset_pipeline():
    """Clear the queue and completed list."""
    with _lock:
        _pipeline_state["queue"] = []
        _pipeline_state["completed"] = []
        _pipeline_state["current_url"] = None
        _pipeline_state["current_status"] = "idle"
        _pipeline_state["error"] = None


# ── Worker Thread ─────────────────────────────────────────────────

def _pipeline_worker():
    """
    Long-running worker that keeps the browser open and processes URLs from the queue.
    Stays alive as long as there are URLs to process OR for up to 5 minutes of idle waiting.
    """
    _update_pipeline(running=True, browser_alive=False, error=None)
    companies_map = load_companies()

    try:
        with SB(uc=True, headless=False) as sb:
            # Load LinkedIn session once
            _load_cookies(sb)
            _update_pipeline(browser_alive=True)
            log_action("pipeline_start", "Browser session started")

            idle_start = None
            IDLE_TIMEOUT = 300  # 5 minutes of no new URLs → close browser

            while _pipeline_state["running"]:
                url = _pop_queue()

                if url is None:
                    # No URLs in queue — wait
                    if idle_start is None:
                        idle_start = time.time()
                    elif time.time() - idle_start > IDLE_TIMEOUT:
                        print("[pipeline] Idle timeout reached, closing browser")
                        break
                    time.sleep(1)
                    continue

                # Got a URL to process
                idle_start = None
                user_skills = _pipeline_state.get("_skills", [])

                print(f"\n[pipeline] Processing: {url}")
                result = _scrape_url_in_session(sb, url, user_skills, companies_map)

                if result:
                    _add_completed({
                        "url": url,
                        "job_id": result.get("id"),
                        "title": result.get("title", "Unknown"),
                        "company": result.get("company", "Unknown"),
                        "rank_score": result.get("rank_score", 0),
                        "status": "done",
                        "error": None,
                    })
                else:
                    _add_completed({
                        "url": url,
                        "job_id": None,
                        "title": None,
                        "company": None,
                        "rank_score": 0,
                        "status": "error",
                        "error": "Could not extract job data",
                    })

    except Exception as e:
        print(f"[pipeline] Fatal error: {e}")
        traceback.print_exc()
        _update_pipeline(error=str(e))
        log_action("pipeline_error", str(e), status="error")

    finally:
        _update_pipeline(running=False, browser_alive=False, current_url=None, current_status="idle")
        log_action("pipeline_stop", "Browser session closed")
        print("[pipeline] Worker stopped, browser closed")


def _parse_linkedin_title(raw: str):
    """
    Parse a LinkedIn page/og title into (title, company, location).
    Handles two formats:
      Public:        "Company hiring Title in Location | LinkedIn"
      Authenticated: "Title | Company | LinkedIn"  (optional "(N) " notif prefix)
    Returns ("", "", "") if it can't parse.
    """
    if not raw:
        return "", "", ""
    raw = raw.strip()
    # strip leading notification count like "(3) "
    raw = re.sub(r"^\(\d+\)\s*", "", raw)
    # drop trailing "| LinkedIn"
    raw = re.sub(r"\s*\|\s*LinkedIn\s*$", "", raw, flags=re.I).strip()

    # Format A: "Company hiring Title in Location"
    m = re.match(r"^(.*?)\s+hiring\s+(.*?)(?:\s+in\s+(.*))?$", raw, re.I)
    if m:
        company = m.group(1).strip()
        title = m.group(2).strip()
        location = (m.group(3) or "").strip()
        return title, company, location

    # Format B: "Title | Company"  (pipe-delimited, authenticated view)
    if "|" in raw:
        parts = [p.strip() for p in raw.split("|") if p.strip()]
        if len(parts) >= 2:
            return parts[0], parts[1], ""
        if len(parts) == 1:
            return parts[0], "", ""

    # Fallback: whole string is the title
    return raw, "", ""


def _extract_job_meta(soup):
    """
    Robustly extract (title, company, location) from a LinkedIn job page.
    Strategy order (most reliable first):
      1. JSON-LD JobPosting structured data
      2. <title> tag ("Company hiring Title in Location | LinkedIn")
      3. og:title / og:description meta tags
      4. CSS class selectors (volatile — last resort)
    """
    title = ""
    company = ""
    location = ""

    # ── 1. JSON-LD structured data ────────────────────────────────
    for script in soup.find_all("script", {"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "")
        except Exception:
            continue
        # data may be a list or a single object
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            if obj.get("@type") == "JobPosting" or "title" in obj and "hiringOrganization" in obj:
                title = title or (obj.get("title") or "")
                org = obj.get("hiringOrganization") or {}
                if isinstance(org, dict):
                    company = company or (org.get("name") or "")
                loc = obj.get("jobLocation") or {}
                if isinstance(loc, list) and loc:
                    loc = loc[0]
                if isinstance(loc, dict):
                    addr = loc.get("address") or {}
                    if isinstance(addr, dict):
                        parts = [addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")]
                        location = location or ", ".join(p for p in parts if p)
        if title and company:
            break

    # ── 2. <title> tag ────────────────────────────────────────────
    # Two known formats:
    #   Public view:        "Company hiring Title in Location | LinkedIn"
    #   Authenticated view: "Title | Company | LinkedIn"  (may have "(N) " prefix)
    if (not title or not company) and soup.title and soup.title.string:
        t, c, loc = _parse_linkedin_title(soup.title.string)
        title = title or t
        company = company or c
        location = location or loc

    # ── 3. og:title / og:description meta ─────────────────────────
    if not title or not company:
        og_title = soup.find("meta", {"property": "og:title"})
        if og_title and og_title.get("content"):
            t, c, loc = _parse_linkedin_title(og_title["content"])
            title = title or t
            company = company or c
            location = location or loc

    # ── 4. CSS selectors (last resort) ────────────────────────────
    if not title:
        title = _soup_text(
            soup,
            "h1.job-details-jobs-unified-top-card__job-title",
            "h1.job-details-jobs-unified-top-card__job-title a",
            "h1.t-24.t-bold",
            "h1.top-card-layout__title",
            "h1.t-24",
            "h1",
        )
    if not company:
        company = _soup_text(
            soup,
            "div.job-details-jobs-unified-top-card__company-name a",
            "div.job-details-jobs-unified-top-card__company-name",
            "a.app-aware-link[href*='/company/']",
            "span.jobs-unified-top-card__company-name",
            "a.topcard__org-name-link",
            ".top-card-layout__card a",
        )
    if not location:
        location = _soup_text(
            soup,
            "div.job-details-jobs-unified-top-card__primary-description-without-tagline",
            "span.jobs-unified-top-card__bullet",
            "span.tvm__text",
            ".topcard__flavor--bullet",
            ".top-card-layout__second-subline span",
        )

    return (
        title.strip() or "Unknown Role",
        company.strip() or "Unknown Company",
        location.strip(),
    )


def _scrape_url_in_session(sb, job_url: str, user_skills: list, companies_map: dict) -> dict | None:
    """Scrape a single job URL using the already-open browser session."""
    try:
        clean_url = _clean_job_url(job_url) or job_url.strip()
        linkedin_id = _job_id_from_url(clean_url) or str(abs(hash(clean_url)))

        # Navigate to job page
        sb.driver.get(clean_url)
        time.sleep(2.5)

        # Human-like scrolling
        sb.driver.execute_script("window.scrollTo(0, 600);")
        time.sleep(0.6)

        # Click "… more" to expand JD
        clicked_more = sb.driver.execute_script("""
            var btns = document.querySelectorAll('button');
            for (var i = 0; i < btns.length; i++) {
                var t = btns[i].innerText.trim();
                if (t === '\u2026 more' || t === '… more' || t.toLowerCase() === 'show more') {
                    btns[i].click();
                    return true;
                }
            }
            return false;
        """)
        if clicked_more:
            print("[pipeline] Clicked '… more' to expand JD")
            time.sleep(0.6)

        sb.driver.execute_script("window.scrollTo(0, 0);")
        time.sleep(0.3)

        soup = BeautifulSoup(sb.driver.page_source, "html.parser")

        # Extract JD
        jd = _jd_text_from_soup(soup)

        # Extract title / company / location (robust multi-strategy)
        title, company, location = _extract_job_meta(soup)
        print(f"[pipeline] Extracted: title={title!r} company={company!r} location={location!r}")

        # DEBUG: if extraction failed, dump the page so we can inspect the real DOM
        if title == "Unknown Role" or company == "Unknown Company":
            try:
                dump_dir = os.path.join(os.path.dirname(__file__), "downloaded_files")
                os.makedirs(dump_dir, exist_ok=True)
                dump_path = os.path.join(dump_dir, "last_page.html")
                with open(dump_path, "w", encoding="utf-8") as f:
                    f.write(sb.driver.page_source)
                # also log quick diagnostics
                page_title = soup.title.string if soup.title else None
                h1s = [h.get_text(" ", strip=True) for h in soup.find_all("h1")][:5]
                ld_count = len(soup.find_all("script", {"type": "application/ld+json"}))
                og = soup.find("meta", {"property": "og:title"})
                print(f"[pipeline][DEBUG] page <title>={page_title!r}")
                print(f"[pipeline][DEBUG] h1 tags={h1s}")
                print(f"[pipeline][DEBUG] json-ld scripts={ld_count} | og:title={og.get('content') if og else None!r}")
                print(f"[pipeline][DEBUG] page source dumped to {dump_path}")
            except Exception as _de:
                print(f"[pipeline][DEBUG] dump failed: {_de}")

        # Work type detection
        work_type = ""
        page_text = soup.get_text(" ", strip=True).lower()
        if "remote" in page_text:
            work_type = "Remote"
        elif "hybrid" in page_text:
            work_type = "Hybrid"
        elif "on-site" in page_text or "onsite" in page_text:
            work_type = "On-site"

        # Experience level
        experience_level = ""
        for label in ["internship", "entry", "associate", "mid-senior", "director", "executive", "senior"]:
            if label in page_text:
                experience_level = label
                break

        # Scoring — case-insensitive/partial company match
        company_info = _match_company(company, companies_map)
        tier = company_info.get("tier", 3)
        skill_score = score_skills(jd, user_skills)
        rank = skill_score + score_company(tier) + score_recency("") + score_exp(experience_level, "")

        job = {
            "linkedin_id": linkedin_id,
            "title": title.strip(),
            "company": company.strip(),
            "company_type": company_info.get("type", "unknown"),
            "company_tier": tier,
            "location": location.strip(),
            "work_type": work_type,
            "experience_level": experience_level,
            "posted_at": "",
            "jd_text": jd,
            "apply_url": clean_url,
            "skill_score": skill_score,
            "rank_score": rank,
        }

        # Save to DB
        conn = get_conn()
        try:
            conn.execute("""
                INSERT OR REPLACE INTO jobs
                (linkedin_id, title, company, company_type, company_tier,
                 location, work_type, experience_level, posted_at,
                 jd_text, apply_url, skill_score, rank_score)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                job["linkedin_id"], job["title"], job["company"],
                job["company_type"], job["company_tier"], job["location"],
                job["work_type"], job["experience_level"], job["posted_at"],
                job["jd_text"], job["apply_url"], job["skill_score"], job["rank_score"],
            ))
            conn.commit()
            row = conn.execute(
                "SELECT id FROM jobs WHERE linkedin_id=?", (linkedin_id,)
            ).fetchone()
            job["id"] = row[0] if row else None
        finally:
            conn.close()

        log_action("pipeline_job_done", f"id={job.get('id')} title={job['title']} @ {job['company']}")
        print(f"[pipeline] Done: {job['title']} @ {job['company']} (id={job.get('id')}, rank={job['rank_score']})")
        return job

    except Exception as e:
        print(f"[pipeline] Error scraping {job_url}: {e}")
        traceback.print_exc()
        log_action("pipeline_job_error", f"url={job_url} error={e}", status="error")
        return None
