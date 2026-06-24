# ─────────────────────────────────────────────────────────────────
# ADD THIS FUNCTION at the bottom of scraper.py
# It lets the frontend scrape a single job by pasting a LinkedIn URL.
# ─────────────────────────────────────────────────────────────────

def scrape_single_job(job_url: str, user_skills: list) -> dict | None:
    """
    Scrape one LinkedIn job page by direct URL.
    Saves to DB, returns the saved job dict (including auto-assigned id).
    Called by POST /scrape/url in main.py.
    """
    from database import get_conn, load_companies
    from bs4 import BeautifulSoup
    import time as _t

    companies_map = load_companies()
    clean_url = _clean_job_url(job_url) or job_url.strip()
    linkedin_id = _job_id_from_url(clean_url) or str(abs(hash(clean_url)))

    with SB(uc=True, headless=False) as sb:
        _load_cookies(sb)
        sb.driver.get(clean_url)
        _t.sleep(4)

        # human-like scroll so LinkedIn doesn't block
        sb.driver.execute_script("window.scrollTo(0, 600);")
        _t.sleep(1)
        sb.driver.execute_script("window.scrollTo(0, 0);")
        _t.sleep(0.5)

        from bs4 import BeautifulSoup
        soup = BeautifulSoup(sb.driver.page_source, "html.parser")

        # JD text (reuse existing helper)
        jd = _jd_text_from_soup(soup)

        # Title — try multiple selectors
        title = (
            _safe_text(sb, "h1.top-card-layout__title") or
            _safe_text(sb, "h1.t-24") or
            _safe_text(sb, "h1") or
            "Unknown Role"
        )

        # Company
        company = (
            _safe_text(sb, "a.topcard__org-name-link") or
            _safe_text(sb, ".top-card-layout__card a") or
            _safe_text(sb, ".topcard__org-name-link") or
            "Unknown Company"
        )

        # Location
        location = (
            _safe_text(sb, ".topcard__flavor--bullet") or
            _safe_text(sb, ".top-card-layout__second-subline span") or
            ""
        )

        # Work type / experience — best-effort from page text
        work_type        = ""
        experience_level = ""
        page_text = soup.get_text(" ", strip=True).lower()
        if "remote"  in page_text: work_type = "Remote"
        elif "hybrid" in page_text: work_type = "Hybrid"
        elif "on-site" in page_text or "onsite" in page_text: work_type = "On-site"

        rank         = score_skills(jd, user_skills)
        company_info = companies_map.get(company.strip().lower(), {})
        tier         = company_info.get("tier", 3)

        job = {
            "linkedin_id":      linkedin_id,
            "title":            title.strip(),
            "company":          company.strip(),
            "company_type":     company_info.get("type", ""),
            "company_tier":     tier,
            "location":         location.strip(),
            "work_type":        work_type,
            "experience_level": experience_level,
            "posted_at":        "",
            "jd_text":          jd,
            "apply_url":        clean_url,
            "rank_score":       rank,
        }

        conn = get_conn()
        try:
            conn.execute("""
                INSERT OR REPLACE INTO jobs
                (linkedin_id, title, company, company_type, company_tier,
                 location, work_type, experience_level, posted_at,
                 jd_text, apply_url, rank_score)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                job["linkedin_id"], job["title"], job["company"],
                job["company_type"], job["company_tier"], job["location"],
                job["work_type"], job["experience_level"], job["posted_at"],
                job["jd_text"], job["apply_url"], job["rank_score"]
            ))
            conn.commit()
            row = conn.execute(
                "SELECT id FROM jobs WHERE linkedin_id=?", (linkedin_id,)
            ).fetchone()
            job["id"] = row[0] if row else None
        finally:
            conn.close()

        print(f"[scraper] scrape_single_job done: {job['title']} @ {job['company']} (id={job['id']})")
        return job
