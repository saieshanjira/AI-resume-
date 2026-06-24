from seleniumbase import SB
import json

with SB(uc=True, headless=False) as sb:
    sb.open("https://www.linkedin.com/login")
    print("Browser is open. Log in manually.")
    print("Once you see your LinkedIn feed, come back here and press ENTER.")
    input("Press ENTER after logging in...")
    sb.open("https://www.linkedin.com/feed")
    sb.sleep(2)
    cookies = sb.get_cookies()
    with open("linkedin_cookies.json", "w") as f:
        json.dump(cookies, f)
    print(f"Saved {len(cookies)} cookies to linkedin_cookies.json")
    print("Done!")