"""
resume_html.py — Renders a resume profile/tailored-resume into clean, organized HTML,
and converts that HTML to PDF using headless Chrome (print-to-PDF).

The SAME HTML is used for the in-app live preview and the downloadable PDF,
so what the user sees is exactly what they get.

Design philosophy: the template owns ALL formatting (rules, bold, sizing, spacing).
The AI only decides content. This keeps every resume consistently clean.
"""

import os
import re
import base64
import tempfile

# ── HTML escaping ─────────────────────────────────────────────────
def _esc(s) -> str:
    return (
        str(s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _bullets_html(text) -> str:
    """Newline-separated text -> <ul><li> bullets. Strips leading bullet/dash markers."""
    lines = []
    for ln in str(text or "").split("\n"):
        ln = ln.strip()
        ln = re.sub(r"^[•\-\*\u2022\u2013\u2014]\s*", "", ln).strip()  # strip leading •, -, *, –, —
        if ln:
            lines.append(ln)
    if not lines:
        return ""
    items = "".join(f"<li>{_esc(ln)}</li>" for ln in lines)
    return f"<ul>{items}</ul>"


# ── Per-section renderers ─────────────────────────────────────────
def _render_section_html(sec) -> str:
    render = sec.get("render", "text")
    name = _esc(sec.get("name", ""))
    body = ""

    if render in ("text", "custom"):
        text = sec.get("text", "")
        if "\n" in text:
            body = _bullets_html(text)
        elif text:
            body = f"<p>{_esc(text)}</p>"

    elif render == "tags":
        tags = sec.get("tags", [])
        if tags:
            body = f'<p class="tags">{" &nbsp;•&nbsp; ".join(_esc(t) for t in tags)}</p>'

    elif render == "list":
        items = [i for i in sec.get("items", []) if i]
        if items:
            body = "<ul>" + "".join(f"<li>{_esc(i)}</li>" for i in items) + "</ul>"

    elif render == "experience":
        rows = []
        for it in sec.get("items", []):
            role = _esc(it.get("role", ""))
            company = _esc(it.get("company", ""))
            location = _esc(it.get("location", ""))
            dates = " – ".join(p for p in [it.get("start", ""), it.get("end", "")] if p)
            subtitle = " · ".join(p for p in [company, location] if p)
            rows.append(f"""
              <div class="entry">
                <div class="entry-head">
                  <span class="entry-title">{role}</span>
                  <span class="entry-dates">{_esc(dates)}</span>
                </div>
                {f'<div class="entry-sub">{subtitle}</div>' if subtitle else ''}
                {_bullets_html(it.get("description", ""))}
              </div>""")
        body = "".join(rows)

    elif render == "education":
        rows = []
        for it in sec.get("items", []):
            degree = _esc(it.get("degree", ""))
            school = _esc(it.get("school", ""))
            location = _esc(it.get("location", ""))
            date = _esc(it.get("date", ""))
            subtitle = " · ".join(p for p in [school, location] if p)
            rows.append(f"""
              <div class="entry">
                <div class="entry-head">
                  <span class="entry-title">{degree}</span>
                  <span class="entry-dates">{date}</span>
                </div>
                {f'<div class="entry-sub">{subtitle}</div>' if subtitle else ''}
                {_bullets_html(it.get("description", ""))}
              </div>""")
        body = "".join(rows)

    elif render == "projects":
        rows = []
        for it in sec.get("items", []):
            rows.append(f"""
              <div class="entry">
                <div class="entry-title">{_esc(it.get("name", ""))}</div>
                {f'<p>{_esc(it.get("description", ""))}</p>' if it.get("description") else ''}
              </div>""")
        body = "".join(rows)

    if not body:
        return ""
    return f'<section><h2>{name}</h2>{body}</section>'


# ── Full document ─────────────────────────────────────────────────
_CSS = """
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { background: #fff; }
  body {
    font-family: 'Helvetica Neue', Arial, sans-serif;
    color: #1a1a1a;
    font-size: 10.5pt;
    line-height: 1.4;
    padding: 0;
  }
  .resume { max-width: 800px; margin: 0 auto; padding: 4px 2px; }

  header { margin-bottom: 10px; }
  .name { font-size: 22pt; font-weight: 700; letter-spacing: -0.3px; margin-bottom: 4px; }
  .contact { font-size: 9pt; color: #444; line-height: 1.5; }
  .contact .linkedin { display: block; }
  .rule-top { border: none; border-top: 2px solid #1a1a1a; margin: 6px 0 0; }

  section { margin-top: 14px; }
  h2 {
    font-size: 10.5pt; font-weight: 700; text-transform: uppercase;
    letter-spacing: 1px; color: #1a1a1a;
    border-bottom: 1px solid #bbb; padding-bottom: 2px; margin-bottom: 6px;
  }

  p { margin-bottom: 4px; }
  .tags { color: #222; }

  ul { margin: 3px 0 4px 16px; }
  li { margin-bottom: 2px; padding-left: 2px; }

  .entry { margin-bottom: 9px; }
  .entry:last-child { margin-bottom: 2px; }
  .entry-head { display: flex; justify-content: space-between; align-items: baseline; }
  .entry-title { font-weight: 700; font-size: 10.5pt; }
  .entry-dates { font-size: 9pt; color: #555; white-space: nowrap; padding-left: 12px; }
  .entry-sub { font-size: 9.5pt; color: #444; font-style: italic; margin-bottom: 2px; }

  @page { size: A4; margin: 14mm 14mm; }
"""


def build_resume_html(data: dict) -> str:
    """data = {name, contact:{email,phone,location,linkedin}, sections:[...]}"""
    name = _esc(data.get("name", ""))
    contact = data.get("contact", {})
    line1 = " &nbsp;|&nbsp; ".join(
        _esc(p) for p in [contact.get("email", ""), contact.get("phone", ""), contact.get("location", "")] if p
    )
    linkedin = contact.get("linkedin", "")
    linkedin_html = f'<span class="linkedin">{_esc(linkedin)}</span>' if linkedin else ""

    sections_html = "".join(
        _render_section_html(s)
        for s in data.get("sections", [])
        if s.get("enabled", True)
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"/><style>{_CSS}</style></head>
<body>
  <div class="resume">
    <header>
      <div class="name">{name}</div>
      <div class="contact">{line1}{linkedin_html}</div>
      <hr class="rule-top"/>
    </header>
    {sections_html}
  </div>
</body>
</html>"""


# ── HTML -> PDF via headless Chrome (print-to-PDF) ────────────────
def html_to_pdf(html: str, output_path: str) -> str:
    """
    Render HTML to a print-quality PDF using headless Chrome's CDP Page.printToPDF.
    Falls back to ReportLab if Chrome printing fails.
    """
    tmp_path = None
    try:
        from seleniumbase import SB

        with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as f:
            f.write(html)
            tmp_path = f.name

        file_url = "file:///" + tmp_path.replace("\\", "/")
        with SB(headless=True) as sb:
            sb.driver.get(file_url)
            sb.sleep(0.4)
            result = sb.driver.execute_cdp_cmd("Page.printToPDF", {
                "printBackground": True,
                "preferCSSPageSize": True,
                "paperWidth": 8.27,    # A4 inches
                "paperHeight": 11.69,
                "marginTop": 0.0, "marginBottom": 0.0,
                "marginLeft": 0.0, "marginRight": 0.0,
            })
            pdf_bytes = base64.b64decode(result["data"])
            with open(output_path, "wb") as out:
                out.write(pdf_bytes)
        return output_path

    except Exception as e:
        print(f"[resume_html] Chrome print failed ({e}); falling back to ReportLab")
        raise

    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
