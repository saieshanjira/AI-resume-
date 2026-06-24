from seleniumbase import SB
from scraper import _load_cookies
from bs4 import BeautifulSoup
import time

SEARCH_URL = "https://www.linkedin.com/jobs/search/?sortBy=DD&keywords=software%20engineer&location=Bengaluru&f_E=4&f_TPR=r604800"

with SB(uc=True, headless=False) as sb:
    _load_cookies(sb)
    sb.driver.get(SEARCH_URL)
    time.sleep(4)
    sb.driver.execute_script("window.scrollTo(0, 400);")
    time.sleep(1)
    sb.driver.execute_script("window.scrollTo(0, 800);")
    time.sleep(1)
    sb.driver.execute_script("window.scrollTo(0, 0);")
    time.sleep(1)

    print(f"Page: {sb.driver.current_url}")

    # Dump ALL button aria-labels on the page
    btns = sb.driver.execute_script("""
        var out = [];
        document.querySelectorAll('button').forEach(function(b) {
            var lbl = b.getAttribute('aria-label') || '';
            var txt = b.innerText.trim();
            if (lbl || txt) out.push({label: lbl, text: txt.substring(0,30)});
        });
        return out;
    """)
    print("\n=== ALL BUTTONS (aria-label + text) ===")
    for b in btns:
        if b['label'] or 'next' in b['text'].lower() or 'page' in b['label'].lower():
            print(f"  label={b['label']!r}  text={b['text']!r}")

    # Check pagination HTML
    source = sb.get_page_source()
    soup = BeautifulSoup(source, "html.parser")

    print("\n=== PAGINATION ELEMENTS ===")
    for el in soup.find_all(attrs={"aria-label": True}):
        lbl = el.get("aria-label", "").lower()
        if "page" in lbl or "next" in lbl or "prev" in lbl:
            print(f"  tag={el.name!r} aria-label={el.get('aria-label')!r} class={el.get('class', [])[:2]}")

    # Raw HTML around pagination
    if "pagination" in source.lower():
        idx = source.lower().find("pagination")
        print(f"\n=== RAW pagination HTML ===")
        print(source[max(0,idx-50):idx+400])
    else:
        print("\n'pagination' not found in source — LinkedIn may be showing all results on one page")
        print(f"Total job cards on page: {len(soup.select('a[href*=\"/jobs/view/\"]'))}")