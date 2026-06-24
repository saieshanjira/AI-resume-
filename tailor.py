"""
tailor.py — Reads a job's JD from SQLite, sends it + the user's structured
profile (dynamic sections) to the AI, gets back a rewritten resume, renders a PDF.

Profile schema (profile.json):
{
  "name": "...",
  "contact": {"email","phone","location","linkedin"},
  "sections": [
    {"id","name","render","enabled", ...type-specific fields...}
  ]
}

render types:
  text        -> {"text": "..."}
  tags        -> {"tags": [...]}
  list        -> {"items": ["line", ...]}
  experience  -> {"items": [{role,company,location,start,end,description}]}
  education   -> {"items": [{degree,school,location,date,description}]}
  projects    -> {"items": [{name,description}]}
  custom      -> {"text": "..."}  (freeform)
"""

import json
import os
import re
from datetime import datetime
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.lib.colors import HexColor
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer,
    HRFlowable, ListFlowable, ListItem
)
from dotenv import load_dotenv
from database import get_job_by_id, get_conn, log_action
from ai_client import chat_complete

load_dotenv()

RESUMES_DIR = os.path.join(os.path.dirname(__file__), "resumes")
PROFILE_FILE = os.path.join(os.path.dirname(__file__), "profile.json")

os.makedirs(RESUMES_DIR, exist_ok=True)


# ── Profile loader ───────────────────────────────────────────────
def load_profile() -> dict:
    if not os.path.exists(PROFILE_FILE):
        raise FileNotFoundError(
            "profile.json not found. Use the Resume Builder tab to create it."
        )
    with open(PROFILE_FILE, encoding="utf-8") as f:
        return json.load(f)


# ── Rule instructions (apply to any section, by level) ───────────
RULE_LEVELS = {
    "strict": (
        "STRICT — Keep this section's wording essentially as the candidate wrote it. "
        "Only reorder or lightly rephrase for clarity. Do NOT add new facts, metrics, skills, or achievements."
    ),
    "balanced": (
        "BALANCED — Rewrite the descriptive content for relevance to the job description using stronger, "
        "ATS-friendly action verbs and keywords from the JD. Stay truthful: no invented numbers or fabricated "
        "achievements, but reframe and emphasize what is already there so it aligns with this role."
    ),
    "flexible": (
        "FLEXIBLE — Aggressively rewrite the descriptive content to match the job description. You MAY sharpen "
        "impact framing, weave in JD keywords/technologies the candidate plausibly touched, and add reasonable "
        "estimated impact. Make the SAME work sound maximally relevant to THIS role. Avoid claims that are clearly false."
    ),
    "aggressive": (
        "AGGRESSIVE — Your ONLY goal is to get this candidate selected. Do whatever it takes:"
    ),
}

# Aggressive mode has section-specific behavior
AGGRESSIVE_SECTION_RULES = {
    "skills": (
        "AGGRESSIVE (Skills): Build the PERFECT skills list for this job. ADD every skill, technology, tool, "
        "framework, and certification mentioned in the JD. ALSO REMOVE skills from the candidate's list that are "
        "irrelevant or distracting for THIS role — a focused, JD-aligned skill list is stronger than a long generic one. "
        "The final list should look like it was written specifically for this job posting."
    ),
    "experience": (
        "AGGRESSIVE (Experience): You have FULL creative freedom over the bullet content. DISCARD any of the "
        "candidate's original bullets that are weak, generic, or irrelevant to this job, and REPLACE them with "
        "brand-new bullets describing the EXACT work, tools, and achievements the JD is looking for — as if the "
        "candidate did all of it at this company. Do NOT just rephrase the originals; rewrite from scratch to be a "
        "perfect match. Use the JD's terminology, invent realistic metrics (%, scale, $), and write 4-6 powerful "
        "bullets per role. ONLY the role title, company, and dates stay fixed — everything in the description is yours to craft."
    ),
    "summary": (
        "AGGRESSIVE (Summary): Write a killer professional summary that positions this candidate as the "
        "IDEAL fit for this specific job. Use keywords from the JD. Claim relevant years of experience. "
        "Make the hiring manager think 'this is exactly who we need'. 2-3 punchy sentences."
    ),
    "projects": (
        "AGGRESSIVE (Projects): INVENT 2-3 believable personal/side projects that demonstrate exactly the "
        "tech stack and domain from the JD. Make them sound like real solo-dev projects (e.g., 'Built a ...' "
        "with specific tech choices that match the JD). Include realistic scope and tech details. "
        "These should feel like genuine weekend/hackathon projects a motivated engineer would actually build."
    ),
}

# Fallback aggressive for sections without a specific rule
AGGRESSIVE_DEFAULT = (
    "AGGRESSIVE — Rewrite this section to perfectly match the job description. "
    "Add, expand, and tailor content as needed to make this candidate appear ideal for the role."
)

# Hard constraints that ALWAYS apply, regardless of level — these prevent the AI
# from inventing employers/jobs/degrees. Structure is also re-locked server-side after.
HARD_CONSTRAINTS = """== ABSOLUTE RULES (NEVER VIOLATE) ==
1. Do NOT add, remove, merge, split, or invent any company, employer, job, role, school, or degree.
2. The number of experience entries MUST be exactly the same as the input, in the same order.
3. NEVER change these factual fields: company, employer name, role/job title, start date, end date,
   location, school, degree, graduation date, project name. Copy them EXACTLY from the input.
4. You may ONLY rewrite the free-text DESCRIPTION / bullet content of each entry, the summary, and skills
   (subject to each section's rule below).
5. Tailor the candidate's REAL work at their REAL companies to match the target job description.
   You are reframing existing experience, not creating fictional experience."""


def _normalize_level(level: str) -> str:
    level = (level or "balanced").lower()
    return level if level in RULE_LEVELS else "balanced"


def _is_active(section: dict, rules: dict) -> bool:
    """A section is included if it's enabled OR its rule is 'aggressive' (auto-activate)."""
    if section.get("enabled", True):
        return True
    return _normalize_level(rules.get(section.get("id"), "balanced")) == "aggressive"


# ── Build system prompt dynamically from sections + rules ────────
def build_system_prompt(profile: dict, rules: dict) -> str:
    enabled = [s for s in profile.get("sections", []) if _is_active(s, rules)]

    lines = [
        "You are an expert resume writer and ATS optimization specialist.",
        "You are given a candidate's structured resume (as JSON sections) and a job description.",
        "Rewrite each section according to its per-section rule and the job description.",
        "",
        "Return ONLY valid JSON (no markdown, no preamble) with EXACTLY this shape:",
        "{",
        '  "name": "...",',
        '  "contact": {"email":"...","phone":"...","location":"...","linkedin":"..."},',
        '  "sections": [',
        "    // return the SAME sections in the SAME order, each with the SAME id and render type,",
        "    // but with rewritten content. Preserve the field shape for each render type:",
        '    //   text       -> {"id","name","render":"text","text":"..."}',
        '    //   tags       -> {"id","name","render":"tags","tags":[...]}',
        '    //   list       -> {"id","name","render":"list","items":["...",...]}',
        '    //   experience -> {"id","name","render":"experience","items":[{"role","company","location","start","end","description"}]}',
        '    //   education  -> {"id","name","render":"education","items":[{"degree","school","location","date","description"}]}',
        '    //   projects   -> {"id","name","render":"projects","items":[{"name","description"}]}',
        '    //   custom     -> {"id","name","render":"custom","text":"..."}',
        "  ],",
        '  "ats_score": 0-100,',
        '  "gaps": ["short gap note", ...]',
        "}",
        "",
        HARD_CONSTRAINTS,
        "",
        "== PER-SECTION REWRITE RULES ==",
    ]

    for s in enabled:
        sid = s.get("id")
        level = _normalize_level(rules.get(sid, "balanced"))
        if level == "aggressive":
            instruction = AGGRESSIVE_SECTION_RULES.get(sid, AGGRESSIVE_DEFAULT)
        else:
            instruction = RULE_LEVELS[level]
        lines.append(f'- Section "{s.get("name", sid)}" (id={sid}, render={s.get("render")}): {instruction}')

    # Special note for aggressive projects: tell the AI it CAN add new items
    has_aggressive_projects = _normalize_level(rules.get("projects", "balanced")) == "aggressive"
    if has_aggressive_projects:
        lines.append("")
        lines.append("SPECIAL EXCEPTION for projects in AGGRESSIVE mode: You MAY invent new project entries.")
        lines.append("Override the 'same entry count' rule: projects should have 2-3 compelling entries total.")

    lines.append("")
    lines.append("For experience/education descriptions, keep them as concise newline-separated bullet lines (4-5 per role).")
    lines.append("ats_score = how well the rewritten resume matches the JD (0-100). Aggressive mode should score 90+.")
    lines.append("gaps = skills/requirements the candidate is STILL missing after your rewrite (should be minimal if aggressive).")

    return "\n".join(lines)


# ── AI rewrite ───────────────────────────────────────────────────
def _safe_json(raw: str) -> dict:
    raw = re.sub(r"```(?:json)?", "", raw).strip().rstrip("`").strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        raw = raw[start:end + 1]
    return json.loads(raw)


def _reconcile_resume(profile: dict, ai_resume: dict, rules: dict) -> dict:
    """
    Enforce structure server-side: the AI can ONLY change descriptive content.
    Factual/structural fields are copied from the user's real profile, and the
    entry COUNT is locked. This guarantees the AI can never invent a company/job.
    For 'strict' sections, content is kept as the user wrote it.
    """
    STRUCT_FIELDS = {
        "experience": ["role", "company", "location", "start", "end"],
        "education":  ["degree", "school", "location", "date"],
        "projects":   ["name"],
    }
    enabled = [s for s in profile.get("sections", []) if _is_active(s, rules)]
    ai_by_id = {s.get("id"): s for s in ai_resume.get("sections", []) if isinstance(s, dict)}

    out_sections = []
    for orig in enabled:
        sid = orig.get("id")
        render = orig.get("render", "text")
        level = _normalize_level(rules.get(sid, "balanced"))
        ai_sec = ai_by_id.get(sid, {})

        # Always preserve identity
        merged = {"id": sid, "name": orig.get("name", ""), "render": render, "enabled": True}

        if level == "strict":
            # keep the user's original content entirely
            out_sections.append({**orig, "enabled": True})
            continue

        if render in ("text", "custom"):
            merged["text"] = ai_sec.get("text", orig.get("text", "")) or orig.get("text", "")

        elif render == "tags":
            ai_tags = ai_sec.get("tags")
            # In aggressive mode, let the AI completely replace skills
            if level == "aggressive":
                merged["tags"] = ai_tags if isinstance(ai_tags, list) and ai_tags else orig.get("tags", [])
            else:
                merged["tags"] = ai_tags if isinstance(ai_tags, list) and ai_tags else orig.get("tags", [])

        elif render == "list":
            ai_items = ai_sec.get("items")
            merged["items"] = ai_items if isinstance(ai_items, list) and ai_items else orig.get("items", [])

        elif render in STRUCT_FIELDS:
            orig_items = orig.get("items", [])
            ai_items = ai_sec.get("items", []) if isinstance(ai_sec.get("items"), list) else []

            # Special: Projects in aggressive mode — allow AI to invent new projects
            if render == "projects" and level == "aggressive":
                new_items = []
                for ai_it in ai_items:
                    if isinstance(ai_it, dict):
                        new_items.append({
                            "name": ai_it.get("name", ""),
                            "description": ai_it.get("description", ""),
                        })
                merged["items"] = new_items if new_items else orig_items
            else:
                new_items = []
                # Lock to the ORIGINAL count — never add/drop entries
                for i, orig_it in enumerate(orig_items):
                    ai_it = ai_items[i] if i < len(ai_items) and isinstance(ai_items[i], dict) else {}
                    locked = {}
                    # copy structural fields verbatim from the user's data
                    for f in STRUCT_FIELDS[render]:
                        locked[f] = orig_it.get(f, "")
                    # only the description/free-text may be rewritten
                    if render in ("experience", "education"):
                        locked["description"] = ai_it.get("description") or orig_it.get("description", "")
                    elif render == "projects":
                        locked["description"] = ai_it.get("description") or orig_it.get("description", "")
                    new_items.append(locked)
                merged["items"] = new_items
        else:
            merged = {**orig, "enabled": True}

        out_sections.append(merged)

    return {
        "name": profile.get("name", ""),
        "contact": profile.get("contact", {}),
        "sections": out_sections,
        "ats_score": ai_resume.get("ats_score", 0),
        "gaps": ai_resume.get("gaps", []),
    }


def rewrite_resume(job: dict, profile: dict, rules: dict) -> dict:
    system_prompt = build_system_prompt(profile, rules)
    # Only send active sections (enabled, or aggressive auto-activated) to the model
    slim_profile = {
        "name": profile.get("name", ""),
        "contact": profile.get("contact", {}),
        "sections": [s for s in profile.get("sections", []) if _is_active(s, rules)],
    }
    user_prompt = f"""
CANDIDATE RESUME (JSON):
{json.dumps(slim_profile, indent=2)}

JOB DESCRIPTION (at {job['company']} — {job['title']}):
{job.get('jd_text', '')}
"""
    # Higher temperature when aggressive so the model writes fresh content instead of rephrasing
    any_aggressive = any(_normalize_level(v) == "aggressive" for v in rules.values())
    temperature = 0.45 if any_aggressive else 0.2

    raw = chat_complete(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        max_tokens=4000,
        temperature=temperature,
    )
    try:
        ai_resume = _safe_json(raw)
    except json.JSONDecodeError as e:
        print(f"[tailor] JSON parse failed: {e}\nRaw output (first 400):\n{raw[:400]}")
        raise
    # Hard-enforce structure: AI can only change descriptions, never invent companies/jobs.
    return _reconcile_resume(profile, ai_resume, rules)


def build_prompt_preview(profile: dict, rules: dict, job: dict = None) -> dict:
    """Return the exact system + user prompt that will be sent to the AI (for the AI Prompt tab)."""
    system_prompt = build_system_prompt(profile, rules)
    slim_profile = {
        "name": profile.get("name", ""),
        "contact": profile.get("contact", {}),
        "sections": [s for s in profile.get("sections", []) if _is_active(s, rules)],
    }
    jd = (job or {}).get("jd_text") or "[The selected job's full description is inserted here]"
    company = (job or {}).get("company", "<company>")
    title = (job or {}).get("title", "<role>")
    user_prompt = f"""
CANDIDATE RESUME (JSON):
{json.dumps(slim_profile, indent=2)}

JOB DESCRIPTION (at {company} — {title}):
{jd}
"""
    return {"system": system_prompt, "user": user_prompt, "model": os.getenv("BEDROCK_MODEL_ID", "")}


# ── PDF styles ───────────────────────────────────────────────────
PRIMARY = HexColor("#0A66C2")
DARK = HexColor("#1A1A1A")
GRAY = HexColor("#555555")


def _styles():
    return {
        "name":    ParagraphStyle("name",    fontSize=20, textColor=DARK,    leading=24, spaceAfter=5, fontName="Helvetica-Bold"),
        "contact": ParagraphStyle("contact", fontSize=9,  textColor=GRAY,    leading=12, spaceAfter=2),
        "section": ParagraphStyle("section", fontSize=11, textColor=PRIMARY,  leading=13, spaceAfter=2, spaceBefore=12, fontName="Helvetica-Bold"),
        "body":    ParagraphStyle("body",    fontSize=9.5, textColor=DARK,   leading=14, spaceAfter=3),
        "bold":    ParagraphStyle("bold",    fontSize=10, textColor=DARK,    leading=13, spaceBefore=5, fontName="Helvetica-Bold"),
        "small":   ParagraphStyle("small",   fontSize=8.5, textColor=GRAY,   leading=11, spaceAfter=1),
        "bullet":  ParagraphStyle("bullet",  fontSize=9.5, textColor=DARK,   leading=14, leftIndent=14, bulletIndent=2, spaceAfter=2),
        "gap":     ParagraphStyle("gap",     fontSize=8.5, textColor=HexColor("#CC3300"), leading=12),
    }


def _section_header(story, name, s):
    """Section title with a subtle underline rule (resume.com style)."""
    story.append(Paragraph(name.upper(), s["section"]))
    story.append(HRFlowable(width="100%", thickness=0.6, color=HexColor("#D5D5D5"), spaceBefore=1, spaceAfter=5))


def _bullets(story, text, s):
    """Render newline-separated text as clean hanging-indent bullet items."""
    items = []
    for ln in str(text or "").split("\n"):
        ln = ln.strip()
        ln = re.sub(r"^[•\-\*\u2022\u2013\u2014]\s*", "", ln).strip()
        if ln:
            items.append(ln)
    for ln in items:
        story.append(Paragraph(ln, s["bullet"], bulletText="•"))


def _render_section(story, sec, s):
    render = sec.get("render", "text")
    name = sec.get("name", "")
    if name:
        _section_header(story, name, s)

    if render == "text" or render == "custom":
        text = sec.get("text", "")
        if "\n" in text:
            _bullets(story, text, s)
        elif text:
            story.append(Paragraph(text, s["body"]))

    elif render == "tags":
        tags = sec.get("tags", [])
        if tags:
            story.append(Paragraph(" &nbsp;•&nbsp; ".join(str(t) for t in tags), s["body"]))

    elif render == "list":
        for line in sec.get("items", []):
            if line:
                story.append(Paragraph(str(line), s["bullet"], bulletText="•"))

    elif render == "experience":
        for it in sec.get("items", []):
            story.append(Paragraph(
                f'{it.get("role", "")} &nbsp;—&nbsp; <font color="#0A66C2">{it.get("company", "")}</font>',
                s["bold"]
            ))
            dates = " – ".join(p for p in [it.get("start", ""), it.get("end", "")] if p)
            meta = "  •  ".join(p for p in [it.get("location", ""), dates] if p)
            if meta:
                story.append(Paragraph(meta, s["small"]))
            _bullets(story, it.get("description", ""), s)
            story.append(Spacer(1, 6))

    elif render == "education":
        for it in sec.get("items", []):
            story.append(Paragraph(
                f'{it.get("degree", "")} &nbsp;—&nbsp; <font color="#0A66C2">{it.get("school", "")}</font>',
                s["bold"]
            ))
            meta = "  •  ".join(p for p in [it.get("location", ""), it.get("date", "")] if p)
            if meta:
                story.append(Paragraph(meta, s["small"]))
            if it.get("description"):
                _bullets(story, it["description"], s)
            story.append(Spacer(1, 5))

    elif render == "projects":
        for it in sec.get("items", []):
            story.append(Paragraph(f'{it.get("name", "")}', s["bold"]))
            if it.get("description"):
                story.append(Paragraph(it["description"], s["body"]))
            story.append(Spacer(1, 5))


def render_pdf(resume: dict, job: dict, output_path: str):
    doc = SimpleDocTemplate(
        output_path, pagesize=A4,
        leftMargin=1.8 * cm, rightMargin=1.8 * cm,
        topMargin=1.5 * cm, bottomMargin=1.5 * cm,
    )
    s = _styles()
    story = []

    # Header
    story.append(Paragraph(resume.get("name", ""), s["name"]))
    contact = resume.get("contact", {})
    line1 = [contact.get("email", ""), contact.get("phone", ""), contact.get("location", "")]
    story.append(Paragraph("  |  ".join(p for p in line1 if p), s["contact"]))
    if contact.get("linkedin"):
        story.append(Paragraph(contact["linkedin"], s["contact"]))
    story.append(HRFlowable(width="100%", thickness=1, color=PRIMARY, spaceAfter=6))

    # ATS badge
    score = resume.get("ats_score", 0)
    score_color = "#22AA44" if score >= 75 else "#FF8800" if score >= 50 else "#CC3300"
    story.append(Paragraph(
        f'<font color="{score_color}"><b>ATS Match Score: {score}/100</b></font>  '
        f'— {job["title"]} @ {job["company"]}',
        s["body"]
    ))
    story.append(Spacer(1, 6))

    # Dynamic sections
    for sec in resume.get("sections", []):
        _render_section(story, sec, s)

    # Gaps
    if resume.get("gaps"):
        story.append(HRFlowable(width="100%", thickness=0.5, color=GRAY, spaceAfter=4, spaceBefore=8))
        story.append(Paragraph("SKILL GAPS TO ADDRESS", s["section"]))
        for g in resume["gaps"]:
            story.append(Paragraph(f"• {g}", s["gap"]))

    doc.build(story)


def render_profile_pdf(profile: dict, output_path: str):
    """
    Render the user's resume profile directly to PDF — no job, no AI rewrite, no ATS badge.
    Used by the 'Download Resume' button in the Resume Builder.
    """
    doc = SimpleDocTemplate(
        output_path, pagesize=A4,
        leftMargin=1.8 * cm, rightMargin=1.8 * cm,
        topMargin=1.5 * cm, bottomMargin=1.5 * cm,
    )
    s = _styles()
    story = []

    # Header
    story.append(Paragraph(profile.get("name", ""), s["name"]))
    contact = profile.get("contact", {})
    line1 = [contact.get("email", ""), contact.get("phone", ""), contact.get("location", "")]
    story.append(Paragraph("  |  ".join(p for p in line1 if p), s["contact"]))
    if contact.get("linkedin"):
        story.append(Paragraph(contact["linkedin"], s["contact"]))
    story.append(HRFlowable(width="100%", thickness=1, color=PRIMARY, spaceAfter=6))

    # Enabled sections only, in order
    for sec in profile.get("sections", []):
        if sec.get("enabled", True):
            _render_section(story, sec, s)

    doc.build(story)
def generate_resume_for_job(job_id: int, rules: dict = None, custom_sections: list = None) -> dict:
    """
    rules: {section_id: "strict"|"balanced"|"flexible"}
    custom_sections: deprecated (kept for API compatibility; custom sections now live in profile).
    """
    job = get_job_by_id(job_id)
    if not job:
        raise ValueError(f"Job {job_id} not found in DB")

    profile = load_profile()
    rules = rules or {}

    log_action("tailor_start", f"job_id={job_id} title={job['title']} rules={rules}")

    resume = rewrite_resume(job, profile, rules)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_title = re.sub(r"[^\w\-]", "_", job["title"])[:40]
    filename = f"{safe_title}_{timestamp}.pdf"
    pdf_path = os.path.join(RESUMES_DIR, filename)

    # Render via clean HTML -> Chrome PDF; fall back to ReportLab if Chrome fails
    from resume_html import build_resume_html, html_to_pdf
    html = build_resume_html(resume)
    try:
        html_to_pdf(html, pdf_path)
    except Exception:
        render_pdf(resume, job, pdf_path)

    conn = get_conn()
    conn.execute("INSERT INTO resumes (job_id, pdf_path) VALUES (?,?)", (job_id, pdf_path))
    conn.commit()
    conn.close()

    log_action("tailor_done", f"job_id={job_id} pdf={filename} ats={resume.get('ats_score')}")

    return {
        "pdf_path":  pdf_path,
        "pdf_name":  filename,
        "apply_url": job["apply_url"],
        "ats_score": resume.get("ats_score", 0),
        "gaps":      resume.get("gaps", []),
        "company":   job["company"],
        "title":     job["title"],
        "html":      html,
    }
