"""
Run once: python seed_companies.py
Calls Cerebras to rate companies → saves to companies.json → seeds the DB.
"""

import json
import os
import time
from openai import OpenAI, RateLimitError
from dotenv import load_dotenv

load_dotenv()

client = OpenAI(
    api_key=os.getenv("CEREBRAS_API_KEY"),
    base_url="https://api.cerebras.ai/v1"
)
MODEL = "gpt-oss-120b"

COMPANIES = [
    # Tier 1 — FAANG / top global product
    "Google", "Amazon", "Microsoft", "Meta", "Apple",
    "Netflix", "Uber", "Airbnb", "Stripe", "Salesforce",
    # Tier 1/2 — strong Indian product
    "Flipkart", "Razorpay", "PhonePe", "Zepto", "CRED",
    "Swiggy", "Zomato", "Meesho", "Groww", "Dream11",
    # Tier 2 — mid-size product / startup
    "Freshworks", "Zoho", "BrowserStack", "Postman", "Chargebee",
    "Darwinbox", "Leadsquared", "Whatfix", "Druva", "Unacademy",
    # Tier 3 — IT services
    "Infosys", "TCS", "Wipro", "Cognizant", "HCLTech",
    "Tech Mahindra", "Mphasis", "LTIMindtree", "Hexaware", "Persistent Systems",
]

PROMPT_TEMPLATE = """
You are a tech industry analyst. Rate each company below as a software engineering employer.

Return ONLY a JSON array — no markdown, no explanation, no extra text.
Each item must have exactly these keys:
  "name"   : company name (string, exactly as given)
  "tier"   : 1 (top/FAANG-level), 2 (strong mid-tier product), or 3 (IT services / mass-hiring)
  "type"   : "product", "service", or "startup"
  "reason" : one short sentence explaining the tier

Companies to rate:
{companies}
"""


def fetch_batch(names: list, retries: int = 5) -> list:
    prompt = PROMPT_TEMPLATE.format(companies="\n".join(f"- {n}" for n in names))
    for attempt in range(retries):
        try:
            resp = client.chat.completions.create(
                model=MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=2500
            )
            raw = resp.choices[0].message.content.strip()
            # strip markdown fences if present
            raw = raw.replace("```json", "").replace("```", "").strip()
            return json.loads(raw)
        except RateLimitError:
            wait = 15 * (attempt + 1)
            print(f"  Rate limited, waiting {wait}s...")
            time.sleep(wait)
        except json.JSONDecodeError as e:
            print(f"  JSON parse failed (attempt {attempt+1}): {e}")
            time.sleep(5)
    raise RuntimeError(f"Failed to fetch batch after {retries} retries")


def fetch_all() -> list:
    chunk_size = 10
    results = []
    chunks = [COMPANIES[i:i+chunk_size] for i in range(0, len(COMPANIES), chunk_size)]
    for i, chunk in enumerate(chunks):
        print(f"  Fetching chunk {i+1}/{len(chunks)}: {chunk[:3]}...")
        results.extend(fetch_batch(chunk))
        if i < len(chunks) - 1:
            time.sleep(8)  # be nice to the API between chunks
    return results


if __name__ == "__main__":
    print("Asking AI to rate companies...")
    ratings = fetch_all()

    # Save JSON
    with open("companies.json", "w") as f:
        json.dump(ratings, f, indent=2)
    print(f"\nSaved {len(ratings)} companies to companies.json\n")

    # Pretty print
    print(f"{'Company':<25} {'Tier':<6} {'Type':<10} Reason")
    print("-" * 80)
    for c in ratings:
        print(f"{c['name']:<25} {c['tier']:<6} {c['type']:<10} {c['reason']}")

    # Seed DB
    from database import init_db, seed_companies_from_json
    init_db()
    seed_companies_from_json("companies.json")
    print("\nDone! companies.json and DB are ready.")
