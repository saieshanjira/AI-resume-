"""
test_one_job.py — Insert one fake job into the DB and open the UI.
Run: python test_one_job.py
"""
import json
from database import save_job, get_all_jobs

fake_job = {
    "linkedin_id":      "test_001",
    "title":            "Senior Backend Engineer",
    "company":          "Razorpay",
    "location":         "Bengaluru, Karnataka, India · Hybrid",
    "work_type":        "Hybrid",
    "experience_level": "Mid-Senior level",
    "posted_at":        "2 hours ago",
    "jd_text":          (
        "We are looking for a Senior Backend Engineer to join our Payments Platform team. "
        "You will design and build scalable microservices using Python and FastAPI, "
        "work closely with product and infra teams, own reliability of core payment flows. "
        "Requirements: 4+ years backend experience, Python, FastAPI or Django, PostgreSQL, "
        "Redis, AWS, Docker, Kubernetes. Strong system design fundamentals. "
        "Nice to have: experience with high-throughput payment systems, Kafka."
    ),
    "apply_url":        "https://www.linkedin.com/jobs/view/test_001/",
    "company_tier":     2,
    "company_type":     "product",
    "skill_score":      32,
    "rank_score":       87,
}

save_job(fake_job)

jobs = get_all_jobs()
print(f"\n✓ DB now has {len(jobs)} job(s)")
for j in jobs:
    print(f"  [{j['id']}] {j['title']} @ {j['company']} | rank={j['rank_score']}")

print("\n→ Now open http://127.0.0.1:8000 — the job card should appear.")
print("  (Make sure uvicorn is running in another terminal)")