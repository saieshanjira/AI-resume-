import json
import os
import re
import time
import threading
import traceback
from bs4 import BeautifulSoup
from seleniumbase import SB
from database import save_job, load_companies, log_action

COOKIES_FILE = "linkedin_cookies.json"

EXP_MAP    = {"internship":"1","entry":"2","associate":"3","mid-senior":"4","director":"5","executive":"6"}
DATE_MAP   = {"past 24 hours":"r86400","past week":"r604800","past month":"r2592000","any time":""}
REMOTE_MAP = {"remote":"2","hybrid":"3","onsite":"1","any":""}

scrape_state = {"running":False,"found":0,"total":0,"status":"idle","error":None}
_lock = threading.Lock()

def _update(**kw):
    with _lock: scrape_state.update(kw)

def get_state():
    with _lock: return dict(scrape_state)

def build_search_url(filters):
    p = ["sortBy=DD"]
    kw  = filters.get("keywords","").replace(" ","%20")
    loc = filters.get("location","").replace(" ","%20")
    if kw:  p.append(f"keywords={kw}")
    if loc: p.append(f"location={loc}")
    exp = EXP_MAP.get(filters.get("experience","").lower())
    if exp: p.append(f"f_E={exp}")
    date = DATE_MAP.get(filters.get("date_posted","").lower(),"")
    if date: p.append(f"f_TPR={date}")
    remote = REMOTE_MAP.get(filters.get("work_type","").lower(),"")
    if remote: p.append(f"f_WT={remote}")
    return "https://www.linkedin.com/jobs/search/?" + "&".join(p)

def score_skills(jd, skills):
    if not skills or not jd: return 0
    hits = sum(1 for s in skills if s.lower() in jd.lower())
    return int((hits / len(skills)) * 40)

def score_company(tier):
    return {1:40, 2:25, 3:5}.get(int(tier), 5)

def score_recency(posted):
    t = posted.lower()
    if "minute" in t: return 30
    nums = re.findall(r"\d+", t)
    n = int(nums[0]) if nums else 99
    if "hour" in t: return 30 if n<=2 else 20 if n<=12 else 15
    if "day"  in t: return 10
    if "week" in t: return 5
    return 3

def score_exp(job_exp, wanted):
    if not wanted: return 10
    return 20 if wanted.lower() in job_exp.lower() else 5

def _safe_text(sb, *selectors):
    for sel in selectors:
        try:
            el = sb.find_element("css selector", sel)
            t = el.text.strip()
            if t:
                print(f"    [selector HIT] {sel!r} => {t[:60]!r}")
                return t
            else:
                print(f"    [selector EMPTY] {sel!r}")
        except Exception:
            print(f"    [selector MISS] {sel!r}")
    return ""

def _safe_attr(sb, attr, *selectors):
    for sel in selectors:
        try:
            el = sb.find_element("css selector", sel)
            v = el.get_attribute(attr)
            if v:
                print(f"    [attr HIT] {sel!r} => {v[:60]!r}")
                return v.strip()
            else:
                print(f"    [attr EMPTY] {sel!r}")
        except Exception:
            print(f"    [attr MISS] {sel!r}")
    return ""

def _load_cookies(sb):
    if not os.path.exists(COOKIES_FILE):
        raise FileNotFoundError("linkedin_cookies.json not found. Run save_session.py first.")
    with open(COOKIES_FILE) as f:
        cookies = json.load(f)
    import time as _t
    sb.driver.get("https://www.linkedin.com")
    _t.sleep(2)
    for c in cookies:
        try:
            c.pop("sameSite", None)
            sb.driver.add_cookie(c)
        except Exception:
            pass
    sb.driver.get("https://www.linkedin.com/feed")
    import time as _t; _t.sleep(5)
    print("[scraper] Session loaded")

def _job_id_from_url(url):
    m = re.search(r"(?:jobs/view/|currentJobId=)(\d+)", url)
    return m.group(1) if m else str(int(time.time() * 1000))

def _normalize_job_url(url):
    if not url:
        return ""
    if url.startswith("/"):
        return "https://www.linkedin.com" + url
    return url

def _clean_job_url(url):
    url = _normalize_job_url(url)
    return re.sub(r"(\d+)/.*", r"\1/", url)

def _norm_line(value):
    value = (value or "").lower().replace("with verification", "")
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())

def _open_job_page(sb, job_url):
    """Use driver.get() — sb.open() triggers bot detection and kills the session."""
    print("[scraper] Opening job page")
    import time as _t
    sb.driver.get(job_url)
    _t.sleep(3)

def _extract_job_urls(sb):
    job_urls = []
    selectors = [
        "a.job-card-list__title",
        "a.job-card-container__link",
        "a[href*='/jobs/view/']",
        "a[data-control-name='jobcard_title']",
    ]
    for sel in selectors:
        try:
            links = sb.find_elements("css selector", sel)
            if links:
                print(f"[scraper] Found {len(links)} links via selector: {sel}")
                for link in links:
                    try:
                        href = link.get_attribute("href")
                        if href and "/jobs/view/" in href:
                            clean = _clean_job_url(href)
                            if clean not in job_urls:
                                job_urls.append(clean)
                    except Exception:
                        pass
                if job_urls:
                    break
        except Exception:
            continue

    if not job_urls:
        print("[scraper] Anchor strategy failed, falling back to page source parsing...")
        try:
            source = sb.get_page_source()
            found = re.findall(r'"(https://www\.linkedin\.com/jobs/view/\d+[^"]*)"', source)
            for url in found:
                clean = _clean_job_url(url)
                if clean not in job_urls:
                    job_urls.append(clean)
            print(f"[scraper] Page source found {len(job_urls)} job URLs")
        except Exception as e:
            print(f"[scraper] Page source fallback failed: {e}")

    return job_urls

def _select_job_on_search_page(sb, job_url):
    job_id = _job_id_from_url(job_url)
    selectors = [
        f"a.job-card-list__title[href*='{job_id}']",
        f"a.job-card-container__link[href*='{job_id}']",
        f"li.jobs-search-results__list-item a[href*='{job_id}']",
        f"a[href*='{job_id}']",
    ]
    try:
        sb.driver.implicitly_wait(0.5)
    except Exception:
        pass

    for sel in selectors:
        try:
            links = sb.find_elements("css selector", sel)
            for link in links:
                try:
                    if not link.is_displayed():
                        continue
                except Exception:
                    pass
                print(f"[scraper] Selecting job from search page via {sel!r}")
                sb.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", link)
                sb.driver.execute_script("arguments[0].click();", link)
                return True
        except Exception as e:
            print(f"[scraper] Search-page selection miss for {sel!r}: {e}")
    return False

def _job_from_card_link(link, user_skills, wanted_exp, companies_map):
    job_url = _clean_job_url(link.get("href", ""))
    job_id = _job_id_from_url(job_url)
    title = link.get("aria-label", "") or link.get_text(" ", strip=True)
    title = title.replace(" with verification", "").replace(" With Verification", "").strip()
    card = link
    for parent in link.parents:
        classes = parent.get("class") or []
        class_text = " ".join(classes)
        if parent.name == "li" or "job-card-container" in class_text or "jobs-search" in class_text:
            card = parent
            break

    card_text = card.get_text("\n", strip=True)
    lines = [line.strip() for line in card_text.splitlines() if line.strip()]
    if not title and lines:
        title = lines[0]

    title_norm = _norm_line(title)
    company = "Unknown"
    location = ""
    posted = ""
    for line in lines:
        lower = line.lower()
        if any(x in lower for x in ["india", "bengaluru", "bangalore", "remote", "hybrid", "on-site", "onsite"]):
            location = line
        if "ago" in lower or "reposted" in lower:
            posted = line
        line_norm = _norm_line(line)
        is_title_like = line_norm and (line_norm == title_norm or line_norm in title_norm or title_norm in line_norm)
        is_noise = any(x in lower for x in [
            "view job",
            "promoted",
            "applicant",
            "ago",
            "viewed",
            "apply",
            "company review time",
            "connections work here",
            "connection works here",
            "alumni work here",
            "easy apply",
            "be an early applicant",
            "actively recruiting",
            "within the past",
            "just now",
            "actively hiring",
        ])
        is_location = any(x in lower for x in ["india", "bengaluru", "bangalore", "remote", "hybrid", "on-site", "onsite"])
        if company == "Unknown" and not is_title_like and not is_noise and not is_location:
            company = line

    work_type = "Not specified"
    if "remote" in card_text.lower():
        work_type = "Remote"
    elif "hybrid" in card_text.lower():
        work_type = "Hybrid"
    elif "on-site" in card_text.lower() or "onsite" in card_text.lower():
        work_type = "On-site"

    comp_info = companies_map.get(company, {"tier": 3, "type": "unknown"})
    tier = int(comp_info.get("tier", 3))
    jd = card_text or title
    ss = score_skills(jd, user_skills)
    rank = ss + score_company(tier) + score_recency(posted) + score_exp("Not specified", wanted_exp)

    return {
        "linkedin_id":      str(job_id),
        "title":            str(title or "Unknown"),
        "company":          str(company),
        "location":         str(location),
        "work_type":        str(work_type),
        "experience_level": "Not specified",
        "posted_at":        str(posted),
        "jd_text":          str(jd),
        "apply_url":        str(job_url),
        "company_tier":     int(tier),
        "company_type":     str(comp_info.get("type", "unknown")),
        "skill_score":      int(ss),
        "rank_score":       int(rank),
    }

def _extract_job_cards(sb, user_skills, wanted_exp, companies_map):
    import time as _t
    # Scroll down the job list panel to trigger lazy loading of all cards
    # LinkedIn only renders ~7 cards initially when a job detail panel is open
    try:
        for scroll_pos in [300, 600, 900, 1200, 1500, 1800, 2200]:
            sb.driver.execute_script(f"window.scrollTo(0, {scroll_pos});")
            _t.sleep(0.3)
        sb.driver.execute_script("window.scrollTo(0, 0);")
        _t.sleep(0.5)
    except Exception:
        pass

    try:
        source = sb.get_page_source()
    except Exception as e:
        print(f"[scraper] Could not read search page source: {e}")
        return []

    soup = BeautifulSoup(source, "html.parser")
    selectors = [
        "a.job-card-list__title[href*='/jobs/view/']",
        "a.job-card-container__link[href*='/jobs/view/']",
        "a[data-control-name='jobcard_title'][href*='/jobs/view/']",
        "a[href*='/jobs/view/']",
    ]
    jobs = []
    seen = set()
    for sel in selectors:
        links = soup.select(sel)
        if not links:
            continue
        for link in links:
            job = _job_from_card_link(link, user_skills, wanted_exp, companies_map)
            if not job or not job["linkedin_id"] or job["linkedin_id"] in seen:
                continue
            seen.add(job["linkedin_id"])
            jobs.append(job)
        if jobs:
            print(f"[scraper] Parsed {len(jobs)} job cards via selector: {sel}")
            break
    return jobs

def _soup_text(soup, *selectors):
    for sel in selectors:
        el = soup.select_one(sel)
        if el:
            text = el.get_text("\n", strip=True)
            if text:
                return text
    return ""

def _about_job_text(soup):
    for marker in soup.find_all(string=re.compile(r"^\s*About the job\s*$", re.I)):
        for parent in marker.parents:
            text = parent.get_text("\n", strip=True)
            if len(text) > 500:
                return text

    text = soup.get_text("\n", strip=True)
    match = re.search(r"(?is)(About the job\s+.+?)(?:\n\s*(?:Similar jobs|People also viewed|More jobs|Recommended for you|See who|Job alerts)\b|$)", text)
    return match.group(1).strip() if match else ""

def _jd_text_from_soup(soup):
    candidates = []

    # PRIMARY: LinkedIn's stable data-testid on the expandable JD span
    el = soup.select_one('span[data-testid="expandable-text-box"]')
    if el:
        for btn in el.select("button"):
            btn.decompose()
        text = el.get_text("\n", strip=True)
        if text:
            candidates.append(text)

    # FALLBACK: old class-based selectors (still work on some LinkedIn variants)
    for sel in [
        "div#job-details",
        "div.jobs-description__content",
        "div.jobs-box__html-content",
        "div.jobs-description-content__text",
        "section.jobs-description",
        "div.jobs-description__container",
        "div.jobs-description",
        "article.jobs-description__container",
    ]:
        el = soup.select_one(sel)
        if el:
            for btn in el.select("button"):
                btn.decompose()
            text = el.get_text("\n", strip=True)
            if text:
                candidates.append(text)

    # LAST RESORT: find the section after "About the job" h2
    about = _about_job_text(soup)
    if about:
        candidates.append(about)

    if not candidates:
        return ""
    return max(candidates, key=len)

def _clean_detail_text(value):
    text = BeautifulSoup(str(value), "html.parser").get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

def _walk_strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _walk_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_strings(item)
    elif isinstance(value, str):
        yield value

def _best_jd_from_payload(payload):
    candidates = []
    for raw in _walk_strings(payload):
        text = _clean_detail_text(raw)
        lower = text.lower()
        if len(text) > 500 and any(x in lower for x in ["about the job", "job description", "responsibilities", "qualifications", "requirements"]):
            candidates.append(text)
    if not candidates:
        for raw in _walk_strings(payload):
            text = _clean_detail_text(raw)
            if len(text) > 900:
                candidates.append(text)
    return max(candidates, key=len) if candidates else ""

def _fetch_job_detail_api(sb, card_job, user_skills, wanted_exp, companies_map):
    job_id = card_job["linkedin_id"]
    script = """
        const jobId = arguments[0];
        const done = arguments[arguments.length - 1];
        const match = document.cookie.match(/JSESSIONID="?([^";]+)"?/);
        const csrf = match ? match[1] : "";
        fetch(`/voyager/api/jobs/jobPostings/${jobId}`, {
            credentials: "include",
            headers: {
                "accept": "application/json",
                "csrf-token": csrf,
                "x-restli-protocol-version": "2.0.0"
            }
        }).then(async (response) => {
            done({ ok: response.ok, status: response.status, text: await response.text() });
        }).catch((error) => done({ ok: false, status: 0, text: String(error) }));
    """
    try:
        sb.driver.set_script_timeout(8)
        result = sb.driver.execute_async_script(script, job_id)
    except Exception as e:
        print(f"[scraper] Internal detail request failed for {job_id}: {e}")
        return None

    if not result or not result.get("ok"):
        print(f"[scraper] Internal detail request miss for {job_id}: status={result.get('status') if result else 'none'}")
        return None

    try:
        payload = json.loads(result.get("text", ""))
    except Exception as e:
        print(f"[scraper] Internal detail JSON parse failed for {job_id}: {e}")
        return None

    jd = _best_jd_from_payload(payload)
    if len(jd) <= max(500, len(card_job.get("jd_text", "")) + 250):
        print(f"[scraper] Internal detail response had no full JD for {job_id}; chars={len(jd)}")
        return None

    company = card_job.get("company", "Unknown")
    comp_info = companies_map.get(company, {"tier": 3, "type": "unknown"})
    tier = int(comp_info.get("tier", 3))
    ss = score_skills(jd, user_skills)
    rank = ss + score_company(tier) + score_recency(card_job.get("posted_at", "")) + score_exp(card_job.get("experience_level", ""), wanted_exp)

    job = dict(card_job)
    job.update({
        "jd_text":      jd,
        "company_tier": int(tier),
        "company_type": str(comp_info.get("type", "unknown")),
        "skill_score":  int(ss),
        "rank_score":   int(rank),
    })
    print(f"[scraper] Internal detail JD chars={len(jd)} title={job['title']!r}")
    return job

def _wait_for_detail_soup(sb, previous_jd="", timeout=4):
    deadline = time.time() + timeout
    best_soup = None
    while time.time() < deadline:
        for sel in [
            "button.jobs-description__footer-button",
            "button[aria-label='Show more']",
            "button[aria-label='Show more, visually expands previously read content above']",
        ]:
            try:
                buttons = sb.find_elements("css selector", sel)
                for btn in buttons:
                    if btn.is_displayed():
                        sb.driver.execute_script("arguments[0].click();", btn)
                        break
            except Exception:
                pass
        soup = BeautifulSoup(sb.get_page_source(), "html.parser")
        best_soup = soup
        jd = _jd_text_from_soup(soup)
        if jd and len(jd) > 120 and jd != previous_jd:
            return soup
        time.sleep(0.2)
    return best_soup

def _scrape_selected_job_pane(sb, card_job, user_skills, wanted_exp, companies_map):
    previous_jd = card_job.get("jd_text", "")
    soup = _wait_for_detail_soup(sb, previous_jd=previous_jd)
    if not soup:
        return None

    title = _soup_text(
        soup,
        "h1.job-details-jobs-unified-top-card__job-title",
        "h1.t-24.t-bold",
        "h1.t-24",
        "h1",
    ) or card_job.get("title", "")
    company = _soup_text(
        soup,
        "div.job-details-jobs-unified-top-card__company-name a",
        "div.job-details-jobs-unified-top-card__company-name",
        "span.jobs-unified-top-card__company-name",
    ) or card_job.get("company", "Unknown")
    location = _soup_text(
        soup,
        "div.job-details-jobs-unified-top-card__primary-description-without-tagline",
        "span.jobs-unified-top-card__bullet",
        "span.tvm__text",
    ) or card_job.get("location", "")
    posted = _soup_text(
        soup,
        "span.jobs-unified-top-card__posted-date",
        "span.job-details-jobs-unified-top-card__posted-date",
        "span.tvm__text--positive",
    ) or card_job.get("posted_at", "")
    jd = _jd_text_from_soup(soup) or card_job.get("jd_text", "")
    if len(jd) <= max(300, len(card_job.get("jd_text", "")) + 120):
        print(f"[scraper] Detail pane did not expose full JD; chars={len(jd)}")
        return None

    detail_text = soup.get_text("\n", strip=True).lower()
    work_type = card_job.get("work_type", "Not specified")
    if "remote" in detail_text:
        work_type = "Remote"
    elif "hybrid" in detail_text:
        work_type = "Hybrid"
    elif "on-site" in detail_text or "onsite" in detail_text:
        work_type = "On-site"

    exp_level = card_job.get("experience_level", "Not specified")
    for label in ["internship", "entry", "associate", "mid-senior", "director", "executive", "senior"]:
        if label in detail_text:
            exp_level = label
            break

    comp_info = companies_map.get(company, {"tier": 3, "type": "unknown"})
    tier = int(comp_info.get("tier", 3))
    ss = score_skills(jd, user_skills)
    rank = ss + score_company(tier) + score_recency(posted) + score_exp(exp_level, wanted_exp)

    job = dict(card_job)
    job.update({
        "title":            str(title or card_job.get("title", "Unknown")),
        "company":          str(company or card_job.get("company", "Unknown")),
        "location":         str(location),
        "work_type":        str(work_type),
        "experience_level": str(exp_level),
        "posted_at":        str(posted),
        "jd_text":          str(jd),
        "company_tier":     int(tier),
        "company_type":     str(comp_info.get("type", "unknown")),
        "skill_score":      int(ss),
        "rank_score":       int(rank),
    })
    print(f"[scraper] Detail pane JD chars={len(job['jd_text'])} title={job['title']!r}")
    return job

def _scrape_job_card_from_search(sb, job_url, user_skills, wanted_exp, companies_map):
    job_url = _normalize_job_url(job_url)
    job_id = _job_id_from_url(job_url)
    try:
        source = sb.get_page_source()
    except Exception as e:
        print(f"[scraper] Could not read search page source: {e}")
        return None

    soup = BeautifulSoup(source, "html.parser")
    link = soup.select_one(f"a[href*='{job_id}']") or soup.select_one("a.job-card-container__link")
    if not link:
        print("[scraper] Could not find first job link in page source")
        return None

    title = link.get("aria-label", "") or link.get_text(" ", strip=True)
    title = title.replace(" with verification", "").replace(" With Verification", "").strip()
    card = link
    for parent in link.parents:
        classes = parent.get("class") or []
        class_text = " ".join(classes)
        if parent.name == "li" or "job-card-container" in class_text or "jobs-search" in class_text:
            card = parent
            break

    card_text = card.get_text("\n", strip=True)
    lines = [line.strip() for line in card_text.splitlines() if line.strip()]
    if not title and lines:
        title = lines[0]

    def _norm_line(value):
        value = value.lower().replace("with verification", "")
        value = re.sub(r"[^a-z0-9]+", " ", value)
        return " ".join(value.split())

    title_norm = _norm_line(title)
    company = "Unknown"
    location = ""
    posted = ""
    for line in lines:
        lower = line.lower()
        if any(x in lower for x in ["india", "bengaluru", "bangalore", "remote", "hybrid", "on-site", "onsite"]):
            location = line
        if "ago" in lower or "reposted" in lower:
            posted = line
        line_norm = _norm_line(line)
        is_title_like = line_norm and (line_norm == title_norm or line_norm in title_norm or title_norm in line_norm)
        is_noise = any(x in lower for x in [
            "view job",
            "promoted",
            "applicant",
            "ago",
            "viewed",
            "apply",
            "company review time",
            "connections work here",
            "connection works here",
            "alumni work here",
            "easy apply",
            "be an early applicant",
            "actively recruiting",
            "within the past",
            "just now",
            "actively hiring",
        ])
        is_location = any(x in lower for x in ["india", "bengaluru", "bangalore", "remote", "hybrid", "on-site", "onsite"])
        if company == "Unknown" and not is_title_like and not is_noise and not is_location:
            company = line

    work_type = "Not specified"
    if "remote" in card_text.lower():
        work_type = "Remote"
    elif "hybrid" in card_text.lower():
        work_type = "Hybrid"
    elif "on-site" in card_text.lower() or "onsite" in card_text.lower():
        work_type = "On-site"

    comp_info = companies_map.get(company, {"tier": 3, "type": "unknown"})
    tier = int(comp_info.get("tier", 3))
    jd = card_text or title
    ss = score_skills(jd, user_skills)
    rank = ss + score_company(tier) + score_recency(posted) + score_exp("Not specified", wanted_exp)

    print("[scraper] First job card snapshot:")
    print(json.dumps({
        "linkedin_id": job_id,
        "title": title,
        "company": company,
        "location": location,
        "posted_at": posted,
        "card_chars": len(card_text),
        "rank_score": rank,
        "apply_url": job_url,
    }, indent=2))

    return {
        "linkedin_id":      str(job_id),
        "title":            str(title or "Unknown"),
        "company":          str(company),
        "location":         str(location),
        "work_type":        str(work_type),
        "experience_level": "Not specified",
        "posted_at":        str(posted),
        "jd_text":          str(jd),
        "apply_url":        str(job_url),
        "company_tier":     int(tier),
        "company_type":     str(comp_info.get("type", "unknown")),
        "skill_score":      int(ss),
        "rank_score":       int(rank),
    }

def _scrape_job_page(sb, job_url, user_skills, wanted_exp, companies_map, open_page=True):
    job_url = _normalize_job_url(job_url)
    if open_page:
        _open_job_page(sb, job_url)
    sb.driver.implicitly_wait(2)

    print(f"[scraper] Page title: {sb.get_title()}")
    print(f"[scraper] Current URL: {sb.get_current_url()}")

    print("\n-- TITLE --")
    title = _safe_text(sb,
        "h1.job-details-jobs-unified-top-card__job-title",
        "h1.t-24.t-bold",
        "h1.t-24",
        "h1")

    print("\n-- COMPANY --")
    company = _safe_text(sb,
        "div.job-details-jobs-unified-top-card__company-name a",
        "div.job-details-jobs-unified-top-card__company-name",
        "a.app-aware-link[href*='/company/']",
        "span.jobs-unified-top-card__company-name")

    print("\n-- LOCATION --")
    location = _safe_text(sb,
        "div.job-details-jobs-unified-top-card__primary-description-without-tagline",
        "span.jobs-unified-top-card__bullet",
        "span.tvm__text")

    print("\n-- POSTED --")
    posted = _safe_text(sb,
        "span.jobs-unified-top-card__posted-date",
        "span.job-details-jobs-unified-top-card__posted-date",
        "span.tvm__text--positive")

    print("\n-- JD --")
    jd = _safe_text(sb,
        "div.jobs-description__content",
        "div#job-details",
        "div.jobs-description",
        "article.jobs-description__container")

    print("\n-- INSIGHTS (work type / exp level) --")
    work_type = "Not specified"
    exp_level = "Not specified"
    try:
        insight_selectors = [
            "li.job-details-jobs-unified-top-card__job-insight span",
            "span.jobs-unified-top-card__workplace-type",
            "li.jobs-unified-top-card__job-insight span",
        ]
        spans = []
        for sel in insight_selectors:
            try:
                spans = sb.find_elements("css selector", sel)
                if spans:
                    print(f"    [insight selector HIT] {sel!r} => {len(spans)} spans")
                    break
            except Exception:
                pass

        for span in spans:
            try:
                txt = str(span.text).strip()
                tl = txt.lower()
                print(f"    [insight span] {txt!r}")
                if any(w in tl for w in ["remote", "hybrid", "on-site", "onsite"]):
                    work_type = txt
                elif any(w in tl for w in ["entry", "mid", "senior", "director", "associate", "intern", "executive"]):
                    exp_level = txt
            except Exception:
                pass
    except Exception:
        pass

    print("\n-- APPLY URL --")
    apply_url = job_url
    try:
        ext_btn = sb.find_element("css selector", "a.jobs-apply-button[href]")
        href = ext_btn.get_attribute("href")
        if href:
            apply_url = href
            print(f"    [apply HIT] {apply_url!r}")
        else:
            print("    [apply EMPTY] using job_url as fallback")
    except Exception:
        print("    [apply MISS] using job_url as fallback")

    print("\n" + "=" * 60)
    print(f"[DEBUG] title:     {title!r}")
    print(f"[DEBUG] company:   {company!r}")
    print(f"[DEBUG] location:  {location!r}")
    print(f"[DEBUG] posted:    {posted!r}")
    print(f"[DEBUG] work_type: {work_type!r}")
    print(f"[DEBUG] exp_level: {exp_level!r}")
    print(f"[DEBUG] jd length: {len(jd)} chars")
    print(f"[DEBUG] apply_url: {apply_url!r}")
    print("=" * 60 + "\n")

    if not title and not company:
        print("[scraper] Empty job page, skipping")
        return None

    comp_info = companies_map.get(company, {"tier": 3, "type": "unknown"})
    tier = int(comp_info.get("tier", 3))

    ss = score_skills(jd, user_skills)
    cs = score_company(tier)
    rs = score_recency(posted)
    es = score_exp(exp_level, wanted_exp)
    rank = ss + cs + rs + es

    print(f"[DEBUG] skill_score={ss} company_score={cs} recency_score={rs} exp_score={es} rank={rank}")

    return {
        "linkedin_id":      str(_job_id_from_url(job_url)),
        "title":            str(title or "Unknown"),
        "company":          str(company or "Unknown"),
        "location":         str(location),
        "work_type":        str(work_type),
        "experience_level": str(exp_level),
        "posted_at":        str(posted),
        "jd_text":          str(jd),
        "apply_url":        str(apply_url),
        "company_tier":     int(tier),
        "company_type":     str(comp_info.get("type", "unknown")),
        "skill_score":      int(ss),
        "rank_score":       int(rank),
    }

def _next_page(sb):
    import time as _t
    try:
        for sel in [
            "button[aria-label='View next page']",
            "li.artdeco-pagination__indicator--number.active + li button",
            "button.artdeco-pagination__button--next",
        ]:
            try:
                btn = sb.find_element("css selector", sel)
                print(f"[scraper] Next page button found via: {sel!r}")
                sb.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                _t.sleep(0.5)
                sb.driver.execute_script("arguments[0].click();", btn)
                _t.sleep(3)
                return True
            except Exception:
                continue

        # Fallback: find via JS by aria-label
        clicked = sb.driver.execute_script("""
            var btns = document.querySelectorAll('button');
            for (var b of btns) {
                var lbl = (b.getAttribute('aria-label') || '').toLowerCase();
                if (lbl.includes('next')) { b.click(); return b.getAttribute('aria-label'); }
            }
            return null;
        """)
        if clicked:
            print(f"[scraper] Next page clicked via JS: {clicked!r}")
            _t.sleep(3)
            return True

        print("[scraper] No next page button found")
        return False
    except Exception as e:
        print(f"[scraper] _next_page error: {e}")
        return False

def run_scrape(filters, user_skills):
    _update(running=True, found=0, total=0, status="running", error=None)
    companies_map = load_companies()
    search_url = build_search_url(filters)
    wanted_exp = filters.get("experience", "")
    max_pages = int(filters.get("max_pages", 1))
    max_jobs = max(1, int(filters.get("max_jobs", 10)))
    detail_mode = filters.get("detail_mode", "fast")
    count = 0
    all_card_jobs = []
    seen_ids = set()

    try:
        log_action("scrape_start", f"URL: {search_url}")
        with SB(uc=True, headless=False) as sb:
            _load_cookies(sb)

            print(f"[scraper] Opened search: {search_url}")
            import time as _t
            sb.driver.get(search_url)
            _t.sleep(4)
            # human-like scroll before reading page — avoids bot detection killing session
            sb.driver.execute_script("window.scrollTo(0, 400);")
            _t.sleep(1)
            sb.driver.execute_script("window.scrollTo(0, 800);")
            _t.sleep(1)
            sb.driver.execute_script("window.scrollTo(0, 0);")
            _t.sleep(1)

            page = 0
            MAX_PAGES_HARD_LIMIT = 10  # safety cap
            while len(all_card_jobs) < max_jobs and page < MAX_PAGES_HARD_LIMIT:
                print(f"[scraper] Collecting job cards from page {page+1}...")
                page_jobs = _extract_job_cards(sb, user_skills, wanted_exp, companies_map)
                new = []
                for job in page_jobs:
                    if job["linkedin_id"] not in seen_ids:
                        seen_ids.add(job["linkedin_id"])
                        new.append(job)
                all_card_jobs.extend(new)
                print(f"[scraper] Page {page+1}: +{len(new)} new cards (total {len(all_card_jobs)})")

                if len(all_card_jobs) >= max_jobs:
                    print(f"[scraper] Reached max_jobs={max_jobs}, stopping collection")
                    break

                if not new:
                    print("[scraper] No new cards on this page, stopping")
                    break

                if not _next_page(sb):
                    print("[scraper] No next page, stopping pagination")
                    break

                page += 1

            all_card_jobs = all_card_jobs[:max_jobs]
            _update(total=len(all_card_jobs))
            print(f"[scraper] Total job cards collected: {len(all_card_jobs)}")

            if not all_card_jobs:
                print("[scraper] No job cards found - check your cookies or selectors")
                _update(running=False, status="done")
                return

            for i, card_job in enumerate(all_card_jobs):
                job_url = card_job["apply_url"]
                print(f"\n[scraper] Saving job {i+1}/{len(all_card_jobs)}: {job_url}")
                try:
                    if detail_mode == "fast" or filters.get("debug_first_card_only"):
                        try:
                            _open_job_page(sb, job_url)

                            # Click the "… more" button to expand the full JD
                            # LinkedIn uses "… more" (with a space) as the button text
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
                                print("[scraper] Clicked '… more' to expand JD")
                                _t.sleep(1)
                            else:
                                print("[scraper] No '… more' button found — grabbing as-is")

                            soup = BeautifulSoup(sb.get_page_source(), "html.parser")
                            jd = _jd_text_from_soup(soup)
                            if jd and len(jd) > 200:
                                card_job["jd_text"] = jd
                                print(f"[scraper] Fast mode JD grabbed: {len(jd)} chars")
                            else:
                                print(f"[scraper] Fast mode JD too short ({len(jd)} chars)")
                        except Exception as _fe:
                            print(f"[scraper] Fast mode failed: {_fe}")
                        job = card_job
                    else:
                        job = card_job
                        try:
                            selected = _select_job_on_search_page(sb, job_url)
                            if selected:
                                detail_job = _scrape_selected_job_pane(
                                    sb,
                                    card_job,
                                    user_skills,
                                    wanted_exp,
                                    companies_map,
                                )
                                if not detail_job:
                                    detail_job = _scrape_job_page(
                                        sb,
                                        job_url,
                                        user_skills,
                                        wanted_exp,
                                        companies_map,
                                        open_page=True,
                                    )
                            else:
                                detail_job = _scrape_job_page(
                                    sb,
                                    job_url,
                                    user_skills,
                                    wanted_exp,
                                    companies_map,
                                    open_page=True,
                                )
                            if detail_job:
                                job = detail_job
                        except Exception:
                            print("[scraper] Detail scrape failed; saving search-card fallback")
                            traceback.print_exc()
                    if job:
                        json.dumps(job)
                        print("[scraper] Job payload prepared for DB:")
                        print(json.dumps({
                            "linkedin_id": job["linkedin_id"],
                            "title": job["title"],
                            "company": job["company"],
                            "location": job["location"],
                            "posted_at": job["posted_at"],
                            "jd_chars": len(job["jd_text"]),
                            "rank_score": job["rank_score"],
                            "apply_url": job["apply_url"],
                        }, indent=2))
                        inserted_id = save_job(job)
                        if inserted_id:
                            count += 1
                            _update(found=count)
                            log_action("job_saved", f"id={inserted_id} linkedin_id={job['linkedin_id']} title={job['title']} company={job['company']}")
                            print(f"[scraper] Saved DB id={inserted_id}: {job['title']} @ {job['company']} | rank={job['rank_score']}")
                        else:
                            log_action("job_ignored", f"linkedin_id={job['linkedin_id']} title={job['title']} company={job['company']}", status="ignored")
                            print(f"[scraper] Job was not inserted, likely duplicate linkedin_id={job['linkedin_id']}")
                except Exception:
                    print(f"[scraper] Error on {job_url}:")
                    traceback.print_exc()
                    log_action("job_error", f"url={job_url}", status="error")
                    continue

        log_action("scrape_done", f"{count} jobs")
        _update(running=False, status="done")
        print(f"[scraper] Done. Saved {count} jobs.")

    except Exception as e:
        print(f"[scraper] Fatal error:")
        traceback.print_exc()
        log_action("scrape_error", str(e), status="error")
        _update(running=False, status="error", error=str(e))


def scrape_single_job(job_url: str, user_skills: list) -> dict | None:
    """
    Scrape one LinkedIn job page by direct URL.
    Saves to DB, returns the saved job dict (including auto-assigned id).
    Called by POST /scrape/url in main.py.
    """
    from database import get_conn, load_companies
    import time as _t

    companies_map = load_companies()
    clean_url = _clean_job_url(job_url) or job_url.strip()
    linkedin_id = _job_id_from_url(clean_url) or str(abs(hash(clean_url)))

    with SB(uc=True, headless=False) as sb:
        _load_cookies(sb)
        sb.driver.get(clean_url)
        _t.sleep(4)

        sb.driver.execute_script("window.scrollTo(0, 600);")
        _t.sleep(1)
        sb.driver.execute_script("window.scrollTo(0, 0);")
        _t.sleep(0.5)

        soup = BeautifulSoup(sb.driver.page_source, "html.parser")

        jd = _jd_text_from_soup(soup)

        title = (
            _safe_text(sb, "h1.top-card-layout__title") or
            _safe_text(sb, "h1.t-24") or
            _safe_text(sb, "h1") or
            "Unknown Role"
        )

        company = (
            _safe_text(sb, "a.topcard__org-name-link") or
            _safe_text(sb, ".top-card-layout__card a") or
            _safe_text(sb, ".topcard__org-name-link") or
            "Unknown Company"
        )

        location = (
            _safe_text(sb, ".topcard__flavor--bullet") or
            _safe_text(sb, ".top-card-layout__second-subline span") or
            ""
        )

        work_type = ""
        experience_level = ""
        page_text = soup.get_text(" ", strip=True).lower()
        if "remote" in page_text:
            work_type = "Remote"
        elif "hybrid" in page_text:
            work_type = "Hybrid"
        elif "on-site" in page_text or "onsite" in page_text:
            work_type = "On-site"

        rank = score_skills(jd, user_skills)
        company_info = companies_map.get(company.strip().lower(), {})
        tier = company_info.get("tier", 3)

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