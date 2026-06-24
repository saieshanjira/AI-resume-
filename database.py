import sqlite3
import os

DB_PATH = os.path.join(os.path.dirname(__file__), "jobs.db")


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            linkedin_id     TEXT UNIQUE,
            title           TEXT,
            company         TEXT,
            location        TEXT,
            work_type       TEXT,
            experience_level TEXT,
            posted_at       TEXT,
            jd_text         TEXT,
            apply_url       TEXT,
            company_tier    INTEGER DEFAULT 3,
            company_type    TEXT DEFAULT 'unknown',
            skill_score     INTEGER DEFAULT 0,
            rank_score      INTEGER DEFAULT 0,
            scraped_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS companies (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            name    TEXT UNIQUE,
            tier    INTEGER,
            type    TEXT,
            reason  TEXT
        );

        CREATE TABLE IF NOT EXISTS resumes (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id      INTEGER REFERENCES jobs(id),
            pdf_path    TEXT,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS agent_logs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            action      TEXT,
            details     TEXT,
            status      TEXT DEFAULT 'ok',
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    conn.commit()
    conn.close()
    print("[DB] Initialized jobs.db")


def reset_jobs():
    """Wipe jobs table for a fresh daily run."""
    conn = get_conn()
    conn.execute("DELETE FROM jobs")
    conn.execute("DELETE FROM resumes")
    conn.commit()
    conn.close()
    print("[DB] Jobs table cleared for fresh run")


def save_job(job: dict):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT OR IGNORE INTO jobs
                (linkedin_id, title, company, location, work_type,
                 experience_level, posted_at, jd_text, apply_url,
                 company_tier, company_type, skill_score, rank_score)
            VALUES
                (:linkedin_id, :title, :company, :location, :work_type,
                 :experience_level, :posted_at, :jd_text, :apply_url,
                 :company_tier, :company_type, :skill_score, :rank_score)
        """, job)
        conn.commit()
        if cur.rowcount == 0:
            print(f"[DB] job ignored as duplicate: linkedin_id={job.get('linkedin_id')}")
            return None
        print(f"[DB] job inserted: id={cur.lastrowid} linkedin_id={job.get('linkedin_id')}")
        return cur.lastrowid
    except Exception as e:
        print(f"[DB] save_job error: {e}")
        return None
    finally:
        conn.close()


def get_all_jobs():
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM jobs ORDER BY rank_score DESC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_job_by_id(job_id: int):
    conn = get_conn()
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def load_companies() -> dict:
    """Return {company_name: {tier, type}} from DB."""
    conn = get_conn()
    rows = conn.execute("SELECT name, tier, type FROM companies").fetchall()
    conn.close()
    return {r["name"]: {"tier": r["tier"], "type": r["type"]} for r in rows}


def seed_companies_from_json(path: str):
    import json
    with open(path) as f:
        companies = json.load(f)
    conn = get_conn()
    conn.executemany(
        "INSERT OR IGNORE INTO companies (name, tier, type, reason) VALUES (?,?,?,?)",
        [(c["name"], c["tier"], c["type"], c.get("reason", "")) for c in companies]
    )
    conn.commit()
    conn.close()
    print(f"[DB] Seeded {len(companies)} companies")


def log_action(action: str, details: str, status: str = "ok"):
    conn = get_conn()
    conn.execute(
        "INSERT INTO agent_logs (action, details, status) VALUES (?,?,?)",
        (action, details, status)
    )
    conn.commit()
    conn.close()
