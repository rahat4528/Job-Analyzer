import sqlite3
import os
import json
import re
import statistics
import uuid
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Optional, Any, Tuple
from core.models import (
    NormalizedJob, CompanyInfo, SalaryInfo, ExperienceRequirement, 
    RemoteEligibility, CandidateEligibility, WorkplaceType, ExperienceLevel
)
from core.normalizer import (
    evaluate_candidate_eligibility, classify_experience_level,
    parse_salary, COUNTRY_REGIONS
)
from core.occupation_taxonomy import normalize_search_query
from core.source_registry import source_registry

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "jobs.db")

VALID_TRACKER_STAGES = [
    "Saved",
    "Planning to Apply",
    "Applied",
    "Interview",
    "Technical Test",
    "Offer",
    "Rejected",
    "Withdrawn",
]

def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcard characters using backslash."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

def _term_matches_boundary(term: str, text: str) -> bool:
    """Match a search term with alphanumeric word boundaries so 'soc' does not match 'Associate'."""
    if not term or not text:
        return False
    return re.search(r'(?<![a-z0-9])' + re.escape(term.lower()) + r'(?![a-z0-9])', text.lower()) is not None

def get_connection():
    db_path = os.environ.get("JOB_ANALYZER_DB_PATH") or DB_PATH
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_connection()
    cursor = conn.cursor()
    
    # 1. Jobs Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        source TEXT,
        title TEXT,
        company_name TEXT,
        company_tier TEXT,
        category_id INTEGER,
        category_name TEXT,
        category_type TEXT,
        country TEXT DEFAULT 'Bangladesh',
        city TEXT DEFAULT 'Dhaka',
        location TEXT,
        workplace_type TEXT DEFAULT 'On-site',
        remote_policy TEXT DEFAULT 'Not Remote',
        allowed_countries TEXT DEFAULT '[]',
        allowed_regions TEXT DEFAULT '[]',
        accepts_international INTEGER DEFAULT 0,
        visa_sponsorship INTEGER DEFAULT 0,
        work_auth_required INTEGER DEFAULT 0,
        publish_date TEXT,
        deadline TEXT,
        min_exp REAL,
        max_exp REAL,
        experience_level TEXT DEFAULT 'Mid Level',
        min_salary REAL,
        max_salary REAL,
        salary_text TEXT,
        salary_disclosed INTEGER,
        currency TEXT DEFAULT 'BDT',
        salary_type TEXT DEFAULT 'not_disclosed',
        salary_usd_min REAL,
        salary_usd_max REAL,
        salary_bdt_min REAL,
        salary_bdt_max REAL,
        job_type TEXT DEFAULT 'FullTime',
        employment_type TEXT DEFAULT 'Full-time',
        vacancies INTEGER DEFAULT 1,
        skills_required TEXT DEFAULT '[]',
        apply_url TEXT,
        job_context TEXT,
        source_reliability TEXT DEFAULT 'major_board',
        canonical_id TEXT,
        alternate_sources TEXT DEFAULT '[]',
        first_seen_at TEXT,
        remote_type TEXT DEFAULT 'UNKNOWN',
        source_type TEXT DEFAULT 'GLOBAL_JOB_BOARD',
        source_job_id TEXT,
        region TEXT DEFAULT 'Worldwide',
        updated_at TEXT,
        collected_at TEXT,
        company_verified INTEGER DEFAULT 0,
        remote_evidence TEXT,
        is_sample INTEGER DEFAULT 0,
        is_user_submitted INTEGER DEFAULT 0,
        owner_id TEXT,
        salary_period TEXT DEFAULT 'Monthly'
    );
    """)

    # Check and add any missing columns for existing DB instances (auto-migration)
    existing_cols = [row[1] for row in cursor.execute("PRAGMA table_info(jobs)").fetchall()]
    migration_cols = {
        "country": "TEXT DEFAULT 'Bangladesh'",
        "city": "TEXT DEFAULT 'Dhaka'",
        "workplace_type": "TEXT DEFAULT 'On-site'",
        "remote_policy": "TEXT DEFAULT 'Not Remote'",
        "allowed_countries": "TEXT DEFAULT '[]'",
        "allowed_regions": "TEXT DEFAULT '[]'",
        "accepts_international": "INTEGER DEFAULT 0",
        "visa_sponsorship": "INTEGER DEFAULT 0",
        "work_auth_required": "INTEGER DEFAULT 0",
        "experience_level": "TEXT DEFAULT 'Unknown'",
        "currency": "TEXT DEFAULT 'BDT'",
        "salary_type": "TEXT DEFAULT 'not_disclosed'",
        "salary_usd_min": "REAL",
        "salary_usd_max": "REAL",
        "salary_bdt_min": "REAL",
        "salary_bdt_max": "REAL",
        "employment_type": "TEXT DEFAULT 'Full-time'",
        "skills_required": "TEXT DEFAULT '[]'",
        "source_reliability": "TEXT DEFAULT 'major_board'",
        "canonical_id": "TEXT",
        "alternate_sources": "TEXT DEFAULT '[]'",
        "remote_type": "TEXT DEFAULT 'UNKNOWN'",
        "source_type": "TEXT DEFAULT 'GLOBAL_JOB_BOARD'",
        "source_job_id": "TEXT",
        "region": "TEXT DEFAULT 'Worldwide'",
        "updated_at": "TEXT",
        "collected_at": "TEXT",
        "company_verified": "INTEGER DEFAULT 0",
        "remote_evidence": "TEXT",
        "is_sample": "INTEGER DEFAULT 0",
        "is_user_submitted": "INTEGER DEFAULT 0",
        "owner_id": "TEXT",
        "salary_period": "TEXT DEFAULT 'Monthly'"
    }
    for col, col_def in migration_cols.items():
        if col not in existing_cols:
            try:
                cursor.execute(f"ALTER TABLE jobs ADD COLUMN {col} {col_def}")
            except Exception:
                pass

    # 2. User Application Tracker Tables (Per-user isolation + stage history)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS user_job_tracker (
        job_id TEXT PRIMARY KEY,
        status TEXT DEFAULT 'Saved',
        notes TEXT DEFAULT '',
        score REAL DEFAULT 0.0,
        application_date TEXT,
        interview_date TEXT,
        recruiter_info TEXT DEFAULT '',
        followup_date TEXT,
        updated_at TEXT,
        FOREIGN KEY(job_id) REFERENCES jobs(id)
    );
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS tracker_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id TEXT NOT NULL DEFAULT 'default',
        job_id TEXT NOT NULL,
        status TEXT DEFAULT 'Saved',
        notes TEXT DEFAULT '',
        score REAL DEFAULT 0.0,
        application_date TEXT,
        interview_date TEXT,
        recruiter_info TEXT DEFAULT '',
        followup_date TEXT,
        job_snapshot TEXT DEFAULT '{}',
        updated_at TEXT,
        UNIQUE(owner_id, job_id)
    );
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS tracker_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id TEXT NOT NULL DEFAULT 'default',
        job_id TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT NOT NULL,
        notes TEXT DEFAULT '',
        changed_at TEXT NOT NULL
    );
    """)

    # 3. Alert Subscriptions & Matched Jobs (separated cleanly)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS alert_subscriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id TEXT NOT NULL DEFAULT 'default',
        title TEXT NOT NULL,
        query TEXT DEFAULT '',
        country TEXT DEFAULT 'Worldwide',
        remote_only INTEGER DEFAULT 1,
        international_only INTEGER DEFAULT 0,
        experience_level TEXT DEFAULT 'Any',
        notify_channel TEXT DEFAULT 'none',
        notify_target TEXT DEFAULT '',
        unsubscribe_token TEXT,
        last_notified_at TEXT,
        is_active INTEGER DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT
    );
    """)

    alert_cols = [row[1] for row in cursor.execute("PRAGMA table_info(alert_subscriptions)").fetchall()]
    for col, col_def in {
        "notify_channel": "TEXT DEFAULT 'none'",
        "notify_target": "TEXT DEFAULT ''",
        "unsubscribe_token": "TEXT",
        "last_notified_at": "TEXT"
    }.items():
        if col not in alert_cols:
            try:
                cursor.execute(f"ALTER TABLE alert_subscriptions ADD COLUMN {col} {col_def}")
            except Exception:
                pass

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS alert_matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        subscription_id INTEGER,
        owner_id TEXT NOT NULL DEFAULT 'default',
        job_id TEXT NOT NULL,
        title TEXT,
        company TEXT,
        category TEXT,
        score REAL DEFAULT 0.0,
        explanation TEXT DEFAULT '',
        salary TEXT DEFAULT '',
        apply_url TEXT,
        matched_at TEXT NOT NULL,
        is_read INTEGER DEFAULT 0,
        UNIQUE(owner_id, job_id)
    );
    """)

    tracker_cols = [row[1] for row in cursor.execute("PRAGMA table_info(user_job_tracker)").fetchall()]
    tracker_migrations = {
        "application_date": "TEXT",
        "interview_date": "TEXT",
        "recruiter_info": "TEXT DEFAULT ''",
        "followup_date": "TEXT"
    }
    for col, col_def in tracker_migrations.items():
        if col not in tracker_cols:
            try:
                cursor.execute(f"ALTER TABLE user_job_tracker ADD COLUMN {col} {col_def}")
            except Exception:
                pass

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_category ON jobs(category_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_country ON jobs(country);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_workplace ON jobs(workplace_type);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_source ON jobs(source);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_jobs_sample ON jobs(is_sample, is_user_submitted);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_tracker_owner ON tracker_entries(owner_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_alerts_owner ON alert_subscriptions(owner_id);")
    conn.commit()
    conn.close()

def upsert_jobs(jobs: List[NormalizedJob]):
    conn = get_connection()
    cursor = conn.cursor()
    now_str = datetime.now(timezone.utc).isoformat()
    
    for j in jobs:
        pub_str = j.publish_date.isoformat() if j.publish_date else None
        dead_str = j.deadline.isoformat() if j.deadline else None
        upd_str = j.updated_at.isoformat() if j.updated_at else now_str
        col_str = j.collected_at.isoformat() if j.collected_at else now_str
        
        cursor.execute("""
        INSERT INTO jobs (
            id, source, title, company_name, company_tier, category_id, category_name, category_type,
            country, city, location, workplace_type, remote_policy, allowed_countries, allowed_regions,
            accepts_international, visa_sponsorship, work_auth_required, publish_date, deadline,
            min_exp, max_exp, experience_level, min_salary, max_salary, salary_text, salary_disclosed,
            currency, salary_type, salary_usd_min, salary_usd_max, salary_bdt_min, salary_bdt_max,
            job_type, employment_type, vacancies, skills_required, apply_url, job_context,
            source_reliability, canonical_id, alternate_sources, first_seen_at,
            remote_type, source_type, source_job_id, region, updated_at, collected_at,
            company_verified, remote_evidence, is_sample, is_user_submitted, owner_id, salary_period
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?
        )
        ON CONFLICT(id) DO UPDATE SET
            title=excluded.title,
            company_name=excluded.company_name,
            company_tier=excluded.company_tier,
            category_id=excluded.category_id,
            category_name=excluded.category_name,
            category_type=excluded.category_type,
            country=excluded.country,
            city=excluded.city,
            location=excluded.location,
            workplace_type=excluded.workplace_type,
            remote_policy=excluded.remote_policy,
            allowed_countries=excluded.allowed_countries,
            allowed_regions=excluded.allowed_regions,
            accepts_international=excluded.accepts_international,
            visa_sponsorship=excluded.visa_sponsorship,
            work_auth_required=excluded.work_auth_required,
            publish_date=COALESCE(excluded.publish_date, jobs.publish_date),
            deadline=excluded.deadline,
            min_exp=excluded.min_exp,
            max_exp=excluded.max_exp,
            experience_level=excluded.experience_level,
            salary_text=excluded.salary_text,
            min_salary=excluded.min_salary,
            max_salary=excluded.max_salary,
            salary_disclosed=excluded.salary_disclosed,
            currency=excluded.currency,
            salary_type=excluded.salary_type,
            salary_usd_min=excluded.salary_usd_min,
            salary_usd_max=excluded.salary_usd_max,
            salary_bdt_min=excluded.salary_bdt_min,
            salary_bdt_max=excluded.salary_bdt_max,
            job_type=excluded.job_type,
            employment_type=excluded.employment_type,
            vacancies=excluded.vacancies,
            skills_required=excluded.skills_required,
            apply_url=excluded.apply_url,
            job_context=excluded.job_context,
            source_reliability=excluded.source_reliability,
            alternate_sources=excluded.alternate_sources,
            remote_type=excluded.remote_type,
            source_type=excluded.source_type,
            source_job_id=excluded.source_job_id,
            region=excluded.region,
            updated_at=excluded.updated_at,
            collected_at=excluded.collected_at,
            company_verified=excluded.company_verified,
            remote_evidence=excluded.remote_evidence,
            is_sample=excluded.is_sample,
            is_user_submitted=excluded.is_user_submitted,
            owner_id=COALESCE(excluded.owner_id, jobs.owner_id),
            salary_period=excluded.salary_period;
        """, (
            j.id, j.source, j.title, j.company.name, j.company.tier, j.category_id, j.category_name, j.category_type,
            j.country, j.city, j.location, j.workplace_type, j.remote_eligibility.policy,
            json.dumps(j.remote_eligibility.allowed_countries), json.dumps(j.remote_eligibility.allowed_regions),
            1 if j.remote_eligibility.accepts_international else 0,
            1 if j.remote_eligibility.visa_sponsorship else 0,
            1 if j.remote_eligibility.requires_work_authorization else 0,
            pub_str, dead_str,
            j.experience.min_years, j.experience.max_years, j.experience_level,
            j.salary.min_salary, j.salary.max_salary, j.salary.raw_text, 1 if j.salary.disclosed else 0,
            j.salary.currency, j.salary.salary_type, j.salary.salary_usd_min, j.salary.salary_usd_max,
            j.salary.salary_bdt_min, j.salary.salary_bdt_max,
            j.job_type, j.employment_type, j.vacancies, json.dumps(j.skills_required),
            j.apply_url, j.job_context, j.source_reliability, j.canonical_id,
            json.dumps(j.alternate_sources), now_str,
            j.remote_type, j.source_type, j.source_job_id, j.region, upd_str, col_str,
            1 if j.company.verified else 0,
            j.remote_eligibility.remote_evidence,
            1 if j.is_sample else 0,
            1 if j.is_user_submitted else 0,
            j.owner_id,
            j.salary.period
        ))
        
    conn.commit()
    conn.close()

def row_to_normalized_job(row: sqlite3.Row, candidate_origin: str = "Bangladesh") -> NormalizedJob:
    """Hydrate a NormalizedJob from a SQLite database row."""
    allowed_countries = json.loads(row["allowed_countries"]) if "allowed_countries" in row.keys() and row["allowed_countries"] else []
    allowed_regions = json.loads(row["allowed_regions"]) if "allowed_regions" in row.keys() and row["allowed_regions"] else []
    skills = json.loads(row["skills_required"]) if "skills_required" in row.keys() and row["skills_required"] else []
    alt_sources = json.loads(row["alternate_sources"]) if "alternate_sources" in row.keys() and row["alternate_sources"] else []

    country = row["country"] if "country" in row.keys() and row["country"] else "Bangladesh"
    workplace_type = row["workplace_type"] if "workplace_type" in row.keys() and row["workplace_type"] else "On-site"
    policy = row["remote_policy"] if "remote_policy" in row.keys() and row["remote_policy"] else "Not Remote"

    remote_elig = RemoteEligibility(
        policy=policy,
        allowed_countries=allowed_countries,
        allowed_regions=allowed_regions,
        accepts_international=bool(row["accepts_international"]) if "accepts_international" in row.keys() else False,
        visa_sponsorship=bool(row["visa_sponsorship"]) if "visa_sponsorship" in row.keys() else False,
        requires_work_authorization=bool(row["work_auth_required"]) if "work_auth_required" in row.keys() else False,
        remote_evidence=row["remote_evidence"] if "remote_evidence" in row.keys() else None
    )

    cand_elig = evaluate_candidate_eligibility(country, workplace_type, remote_elig, candidate_origin)

    pub_date = datetime.fromisoformat(row["publish_date"]) if row["publish_date"] else None
    dead_date = datetime.fromisoformat(row["deadline"]) if row["deadline"] else None
    upd_date = datetime.fromisoformat(row["updated_at"]) if "updated_at" in row.keys() and row["updated_at"] else None
    col_date = datetime.fromisoformat(row["collected_at"]) if "collected_at" in row.keys() and row["collected_at"] else None

    rem_type = row["remote_type"] if "remote_type" in row.keys() and row["remote_type"] else ("REMOTE" if workplace_type == "Remote" else ("HYBRID" if workplace_type == "Hybrid" else "ONSITE"))
    src_type = row["source_type"] if "source_type" in row.keys() and row["source_type"] else "GLOBAL_JOB_BOARD"
    src_jid = row["source_job_id"] if "source_job_id" in row.keys() else None
    reg = row["region"] if "region" in row.keys() and row["region"] else "Worldwide"
    if reg == "Worldwide" and country and country != "Worldwide":
        reg = COUNTRY_REGIONS.get(country, "Worldwide")
    comp_verified = bool(row["company_verified"]) if "company_verified" in row.keys() and row["company_verified"] is not None else False
    is_sample = bool(row["is_sample"]) if "is_sample" in row.keys() and row["is_sample"] is not None else False
    is_user_sub = bool(row["is_user_submitted"]) if "is_user_submitted" in row.keys() and row["is_user_submitted"] is not None else False
    owner_id = row["owner_id"] if "owner_id" in row.keys() else None
    sal_period = row["salary_period"] if "salary_period" in row.keys() and row["salary_period"] else "Monthly"

    return NormalizedJob(
        id=row["id"],
        source=row["source"],
        source_type=src_type,
        source_job_id=src_jid,
        title=row["title"],
        company=CompanyInfo(name=row["company_name"], tier=row["company_tier"], verified=comp_verified),
        category_id=row["category_id"],
        category_name=row["category_name"],
        category_type=row["category_type"],
        country=country,
        city=row["city"] if "city" in row.keys() else "Dhaka",
        location=row["location"],
        region=reg,
        workplace_type=workplace_type,
        remote_type=rem_type,
        remote_eligibility=remote_elig,
        candidate_eligibility=cand_elig,
        publish_date=pub_date,
        deadline=dead_date,
        updated_at=upd_date,
        collected_at=col_date,
        experience=ExperienceRequirement(
            min_years=row["min_exp"],
            max_years=row["max_exp"],
            raw_text=f"{row['min_exp']}y+" if (row["min_exp"] is not None and row["min_exp"] > 0) else ""
        ),
        experience_level=row["experience_level"] if "experience_level" in row.keys() and row["experience_level"] else "Unknown",
        salary=SalaryInfo(
            disclosed=bool(row["salary_disclosed"]),
            min_salary=row["min_salary"],
            max_salary=row["max_salary"],
            currency=row["currency"] if "currency" in row.keys() else "BDT",
            period=sal_period,
            raw_text=row["salary_text"] or "Negotiable",
            salary_type=row["salary_type"] if "salary_type" in row.keys() and row["salary_type"] else "not_disclosed",
            salary_usd_min=row["salary_usd_min"] if "salary_usd_min" in row.keys() else None,
            salary_usd_max=row["salary_usd_max"] if "salary_usd_max" in row.keys() else None,
            salary_bdt_min=row["salary_bdt_min"] if "salary_bdt_min" in row.keys() else None,
            salary_bdt_max=row["salary_bdt_max"] if "salary_bdt_max" in row.keys() else None
        ),
        job_type=row["job_type"],
        employment_type=row["employment_type"] if "employment_type" in row.keys() and row["employment_type"] else "Full-time",
        vacancies=row["vacancies"],
        skills_required=skills,
        job_context=row["job_context"] or "",
        apply_url=row["apply_url"],
        source_reliability=row["source_reliability"] if "source_reliability" in row.keys() and row["source_reliability"] else "major_board",
        canonical_id=row["canonical_id"] if "canonical_id" in row.keys() else None,
        alternate_sources=alt_sources,
        is_sample=is_sample,
        is_user_submitted=is_user_sub,
        owner_id=owner_id
    )

def get_job_by_id(job_id: str) -> Optional[NormalizedJob]:
    """Retrieve a single NormalizedJob by ID from SQLite database."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        return row_to_normalized_job(row)
    return None

def search_global_jobs(
    q: Optional[str] = None,
    category_id: Optional[int] = None,
    country: Optional[str] = None,
    workplace_type: Optional[str] = None,
    remote_policy: Optional[str] = None,
    experience_level: Optional[str] = None,
    employment_type: Optional[str] = None,
    visa_sponsorship: Optional[bool] = None,
    candidate_origin: str = "Bangladesh",
    sort_by: str = "recent",
    source: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    min_salary: Optional[float] = None,
    max_salary: Optional[float] = None,
    salary_currency: str = "BDT",
    salary_period: str = "Monthly",
    freshness_days: Optional[int] = None,
    include_sample: bool = False,
    owner_id: Optional[str] = None,
    exclude_expired: bool = True,
    internship_mode: bool = False
) -> List[NormalizedJob]:
    """Backward-compatible entry point returning List[NormalizedJob]."""
    jobs, _ = search_global_jobs_with_diagnostics(
        q=q,
        category_id=category_id,
        country=country,
        workplace_type=workplace_type,
        remote_policy=remote_policy,
        experience_level=experience_level,
        employment_type=employment_type,
        visa_sponsorship=visa_sponsorship,
        candidate_origin=candidate_origin,
        sort_by=sort_by,
        source=source,
        limit=limit,
        offset=offset,
        min_salary=min_salary,
        max_salary=max_salary,
        salary_currency=salary_currency,
        salary_period=salary_period,
        freshness_days=freshness_days,
        include_sample=include_sample,
        owner_id=owner_id,
        exclude_expired=exclude_expired,
        internship_mode=internship_mode
    )
    return jobs

def search_global_jobs_with_diagnostics(
    q: Optional[str] = None,
    category_id: Optional[int] = None,
    country: Optional[str] = None,
    workplace_type: Optional[str] = None,
    remote_policy: Optional[str] = None,
    experience_level: Optional[str] = None,
    employment_type: Optional[str] = None,
    visa_sponsorship: Optional[bool] = None,
    candidate_origin: str = "Bangladesh",
    sort_by: str = "recent",
    source: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    min_salary: Optional[float] = None,
    max_salary: Optional[float] = None,
    salary_currency: str = "BDT",
    salary_period: str = "Monthly",
    freshness_days: Optional[int] = None,
    include_sample: bool = False,
    owner_id: Optional[str] = None,
    exclude_expired: bool = True,
    internship_mode: bool = False
) -> Tuple[List[NormalizedJob], Dict[str, Any]]:
    """
    Production-grade global search pipeline:
    - Excludes sample/synthesized listings and private paste submissions by default.
    - Normalizes queries via deliberate occupation taxonomy and escapes LIKE wildcards.
    - Strictly excludes Bangladesh/BDJobs from worldwide & international queries.
    - Enforces bounded pagination (limit/offset) and returns true total_matches.
    """
    init_db()
    conn = get_connection()
    cursor = conn.cursor()

    limit = max(1, min(int(limit or 100), 200))
    offset = max(0, int(offset or 0))

    total_in_db = cursor.execute(
        "SELECT count(*) FROM jobs WHERE COALESCE(is_sample, 0) = 0 AND COALESCE(is_user_submitted, 0) = 0"
    ).fetchone()[0]
    all_reg_sources = source_registry.get_all_sources()
    active_sources_cnt = len([s for s in all_reg_sources if s.status in ["ACTIVE", "PARTIAL"]])
    unavail_sources_cnt = len(all_reg_sources) - active_sources_cnt

    conditions = []
    params: List[Any] = []

    if not include_sample:
        conditions.append("COALESCE(is_sample, 0) = 0")

    if owner_id:
        conditions.append("(COALESCE(is_user_submitted, 0) = 0 OR owner_id = ?)")
        params.append(owner_id)
    else:
        conditions.append("COALESCE(is_user_submitted, 0) = 0")

    if exclude_expired:
        now_iso = datetime.now(timezone.utc).isoformat()
        conditions.append("(deadline IS NULL OR deadline = '' OR deadline >= ?)")
        params.append(now_iso)

    if internship_mode:
        conditions.append(
            "(experience_level = 'Internship' OR LOWER(employment_type) = 'internship' "
            "OR LOWER(title) LIKE '%intern%' OR LOWER(title) LIKE '%trainee%' "
            "OR LOWER(title) LIKE '%apprentice%' OR LOWER(title) LIKE '%co-op%')"
        )
        cutoff_30d = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
        conditions.append("(deadline IS NULL OR deadline = '' OR deadline <= ?)")
        params.append(cutoff_30d)

    # Source filter
    if source and source.lower() not in ["all", "any", ""]:
        conditions.append("source LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(source)}%")

    # Category filter
    if category_id is not None and int(category_id) > 0:
        conditions.append("category_id = ?")
        params.append(int(category_id))

    # Location / Country Filter & Strict BDJobs Exclusion
    # Exclude BDJobs when user explicitly picks Worldwide or a non-Bangladesh country;
    # keep both BD and global sources when no country filter is applied.
    is_explicit_worldwide = bool(country and country.lower() in ["worldwide", "remote worldwide"])
    has_international_country = bool(country and country.lower() not in ["all", "any", "worldwide", "remote worldwide", "bangladesh", "bd", "worldwide & bangladesh"])
    is_worldwide_search = not country or country.lower() in ["all", "worldwide", "any", "remote worldwide"]

    if is_explicit_worldwide or has_international_country:
        conditions.append("source != 'BDJobs'")

    if not is_worldwide_search:
        c_lower = country.lower()
        if c_lower in ["european union", "eu", "europe"]:
            conditions.append("(region = 'Europe' OR country IN ('Germany', 'United Kingdom', 'France', 'Netherlands', 'Ireland', 'Sweden', 'Switzerland', 'Poland', 'Spain', 'Italy') OR (workplace_type = 'Remote' AND remote_policy = 'Worldwide'))")
        elif c_lower in ["united states", "usa", "us"]:
            conditions.append("(country = 'United States' OR location LIKE '%united states%' OR location LIKE '%usa%' OR (workplace_type = 'Remote' AND (remote_policy = 'Worldwide' OR allowed_countries LIKE '%United States%')))")
        elif c_lower in ["united kingdom", "uk"]:
            conditions.append("(country = 'United Kingdom' OR location LIKE '%united kingdom%' OR location LIKE '%uk%' OR (workplace_type = 'Remote' AND (remote_policy = 'Worldwide' OR allowed_countries LIKE '%United Kingdom%')))")
        elif c_lower == "germany":
            conditions.append("(country = 'Germany' OR location LIKE '%germany%' OR location LIKE '%berlin%' OR location LIKE '%munich%' OR (workplace_type = 'Remote' AND (remote_policy = 'Worldwide' OR allowed_countries LIKE '%Germany%')))")
        elif c_lower == "india":
            conditions.append("(country = 'India' OR location LIKE '%india%' OR location LIKE '%bangalore%' OR location LIKE '%bengaluru%' OR (workplace_type = 'Remote' AND (remote_policy = 'Worldwide' OR allowed_countries LIKE '%India%')))")
        elif c_lower == "singapore":
            conditions.append("(country = 'Singapore' OR location LIKE '%singapore%' OR (workplace_type = 'Remote' AND (remote_policy = 'Worldwide' OR allowed_countries LIKE '%Singapore%')))")
        elif c_lower == "canada":
            conditions.append("(country = 'Canada' OR location LIKE '%canada%' OR location LIKE '%toronto%' OR (workplace_type = 'Remote' AND (remote_policy = 'Worldwide' OR allowed_countries LIKE '%Canada%')))")
        elif c_lower == "bangladesh":
            conditions.append("(country = 'Bangladesh' OR location LIKE '%bangladesh%' OR location LIKE '%dhaka%')")
        else:
            esc_c = _escape_like(country)
            conditions.append("(country = ? OR location LIKE ? ESCAPE '\\' OR (workplace_type = 'Remote' AND remote_policy = 'Worldwide'))")
            params.extend([country, f"%{esc_c}%"])

    # Workplace mode / Remote filter
    has_remote_requested = bool(
        (workplace_type and workplace_type.lower() == "remote") or
        (q and "remote" in q.lower()) or
        (country and "remote" in country.lower())
    )
    if has_remote_requested:
        conditions.append("workplace_type = 'Remote'")
        if is_worldwide_search:
            conditions.append("(remote_policy = 'Worldwide' OR location LIKE '%worldwide%' OR location LIKE '%anywhere%' OR location LIKE '%global%')")
            conditions.append("location NOT LIKE '%us only%' AND location NOT LIKE '%united states only%'")
    elif workplace_type and workplace_type.lower() not in ["all", "any"]:
        conditions.append("workplace_type = ?")
        params.append(workplace_type)

    if remote_policy and remote_policy.lower() not in ["all", "any"]:
        conditions.append("remote_policy = ?")
        params.append(remote_policy)

    if experience_level and experience_level.lower() not in ["all", "any"]:
        conditions.append("experience_level = ?")
        params.append(experience_level)

    if employment_type and employment_type.lower() not in ["all", "any"]:
        conditions.append("LOWER(employment_type) = LOWER(?)")
        params.append(employment_type.strip())

    if visa_sponsorship is True:
        conditions.append("visa_sponsorship = 1")

    # Freshness filter
    if freshness_days and int(freshness_days) > 0:
        cutoff_date = (datetime.now(timezone.utc) - timedelta(days=int(freshness_days))).isoformat()
        conditions.append("(publish_date >= ? OR updated_at >= ?)")
        params.extend([cutoff_date, cutoff_date])

    # Salary range filter (canonical annual BDT)
    if min_salary is not None and float(min_salary) > 0:
        val_min = float(min_salary)
        ann_bdt_min = (val_min if salary_period.lower() == "annual" else val_min * 12.0) * 120.0 if salary_currency.upper() == "USD" else (val_min * 12.0 if salary_period.lower() == "monthly" else val_min)
        conditions.append("salary_disclosed = 1 AND COALESCE(salary_bdt_max, salary_bdt_min) >= ?")
        params.append(ann_bdt_min)

    if max_salary is not None and float(max_salary) > 0:
        val_max = float(max_salary)
        ann_bdt_max = (val_max if salary_period.lower() == "annual" else val_max * 12.0) * 120.0 if salary_currency.upper() == "USD" else (val_max * 12.0 if salary_period.lower() == "monthly" else val_max)
        conditions.append("salary_disclosed = 1 AND COALESCE(salary_bdt_min, salary_bdt_max) <= ?")
        params.append(ann_bdt_max)

    # Deliberate Query Expansion using Occupation Taxonomy (escaped LIKE + word-boundary refinement)
    query_terms: List[str] = []
    clean_query = ""
    if q and q.strip():
        raw_tokens = [w for w in q.split() if w.lower() not in ["job", "jobs", "remote", "worldwide", "international"]]
        clean_query = " ".join(raw_tokens).strip() if raw_tokens else q.strip()
        query_terms = [t for t in normalize_search_query(clean_query) if t]
        if not query_terms:
            query_terms = [q.strip().lower()]

        if query_terms:
            token_conds = []
            for term in query_terms:
                esc_term = _escape_like(term)
                token_conds.append("(title LIKE ? ESCAPE '\\' OR skills_required LIKE ? ESCAPE '\\' OR job_context LIKE ? ESCAPE '\\')")
                p = f"%{esc_term}%"
                params.extend([p, p, p])
            # Also match jobs where individual tokens of a multi-word query appear in title/skills
            q_words = [w for w in clean_query.lower().split() if len(w) >= 2]
            if len(q_words) >= 2:
                all_w_conds = []
                for w in q_words:
                    esc_w = _escape_like(w)
                    all_w_conds.append("(title LIKE ? ESCAPE '\\' OR skills_required LIKE ? ESCAPE '\\')")
                    pw = f"%{esc_w}%"
                    params.extend([pw, pw])
                token_conds.append("(" + " AND ".join(all_w_conds) + ")")
            conditions.append("(" + " OR ".join(token_conds) + ")")

    where_clause = " WHERE " + " AND ".join(conditions) if conditions else ""

    # True total matching count before pagination
    count_sql = f"SELECT COUNT(*) FROM jobs{where_clause}"
    total_matches = cursor.execute(count_sql, params).fetchone()[0]

    order_clause = "ORDER BY publish_date DESC, rowid DESC"
    if sort_by == "salary_desc":
        order_clause = "ORDER BY COALESCE(salary_usd_max, salary_usd_min, 0) DESC, publish_date DESC"
    elif sort_by == "salary_asc":
        order_clause = "ORDER BY CASE WHEN salary_usd_min > 0 THEN salary_usd_min ELSE 99999999 END ASC, publish_date DESC"
    elif sort_by == "deadline":
        order_clause = "ORDER BY CASE WHEN deadline IS NOT NULL AND deadline != '' THEN deadline ELSE '9999-12-31' END ASC, publish_date DESC"

    if (q and q.strip()) or internship_mode:
        # Fetch candidate window up to 1200 rows for boundary validation and relevance sorting
        sql = f"SELECT * FROM jobs{where_clause} {order_clause} LIMIT ?"
        rows = cursor.execute(sql, params + [max(1200, limit + offset)]).fetchall()
    else:
        sql = f"SELECT * FROM jobs{where_clause} {order_clause} LIMIT ? OFFSET ?"
        rows = cursor.execute(sql, params + [limit, offset]).fetchall()

    conn.close()

    hydrated = [row_to_normalized_job(r, candidate_origin) for r in rows]

    # Enforce strict internship word-boundary check in Python (prevents "Internal" / "Manager" slips)
    if internship_mode:
        hydrated = [
            j for j in hydrated
            if j.experience_level == "Internship"
            or j.employment_type == "Internship"
            or re.search(r'\b(intern|internship|trainee|apprentice|co-op)\b', j.title, re.I)
        ]

    # Enforce word-boundary matching & weighted relevance ranking (Title > Skills > Description)
    if q and q.strip():
        primary_q = clean_query.lower().strip() or q.lower().strip()
        q_words = [w for w in primary_q.split() if len(w) >= 2]

        def score_and_verify(job: NormalizedJob) -> float:
            t = job.title or ""
            s = " ".join(job.skills_required or [])
            d = job.job_context or ""
            ts = f"{t} {s}"

            if _term_matches_boundary(primary_q, t):
                return 200.0 if primary_q == t.lower().strip() else 120.0
            if any(_term_matches_boundary(term, t) for term in query_terms):
                return 90.0
            if len(q_words) >= 2 and all(_term_matches_boundary(w, ts) for w in q_words):
                return 80.0
            if any(_term_matches_boundary(term, s) for term in query_terms):
                return 50.0
            if any(_term_matches_boundary(term, d) for term in query_terms):
                return 15.0
            return 0.0

        scored_pairs = [(score_and_verify(j), j) for j in hydrated]
        hydrated = [j for rel, j in scored_pairs if rel > 0.0]
        total_matches = len(hydrated)

        def get_sort_date(j: NormalizedJob) -> datetime:
            if not j.publish_date:
                return datetime.min.replace(tzinfo=timezone.utc)
            if j.publish_date.tzinfo is None:
                return j.publish_date.replace(tzinfo=timezone.utc)
            return j.publish_date

        if sort_by in ["recent", "relevance"]:
            hydrated.sort(key=lambda j: (score_and_verify(j), get_sort_date(j)), reverse=True)
        hydrated = hydrated[offset:offset + limit]
    elif internship_mode:
        total_matches = len(hydrated)
        hydrated = hydrated[offset:offset + limit]

    diagnostics = {
        "query": q,
        "normalized_terms": query_terms,
        "sources_queried": active_sources_cnt,
        "sources_active": active_sources_cnt,
        "sources_unavailable": unavail_sources_cnt,
        "total_evaluated": total_in_db,
        "total_matches": total_matches,
        "matching_title_or_skills": total_matches,
        "matching_location": len([j for j in hydrated if not country or country.lower() in ["all", "worldwide"] or country.lower() in j.country.lower() or country.lower() in j.location.lower()]),
        "matching_remote": len([j for j in hydrated if not has_remote_requested or j.workplace_type == "Remote"]),
        "final_results": len(hydrated),
        "limit": limit,
        "offset": offset,
        "explanation": f"Showing {len(hydrated)} of {total_matches} matching jobs (evaluated {total_in_db} live postings across {active_sources_cnt} active global sources)." if hydrated else "No matching jobs found from currently available sources with active endpoints."
    }

    return hydrated, diagnostics

def get_country_explorer_stats(include_sample: bool = False) -> List[Dict[str, Any]]:
    """Aggregate vacancies, remote percentage, top companies, and visa positions per country."""
    init_db()
    conn = get_connection()
    cursor = conn.cursor()

    sample_filter = "" if include_sample else "AND COALESCE(is_sample, 0) = 0 AND COALESCE(is_user_submitted, 0) = 0"

    sql = f"""
    SELECT 
        country,
        COUNT(*) as total_jobs,
        SUM(CASE WHEN workplace_type = 'Remote' THEN 1 ELSE 0 END) as remote_jobs,
        SUM(CASE WHEN visa_sponsorship = 1 THEN 1 ELSE 0 END) as visa_jobs,
        AVG(CASE WHEN salary_usd_min IS NOT NULL AND salary_usd_min >= 3000 THEN salary_usd_min ELSE NULL END) as avg_min_usd
    FROM jobs
    WHERE country IS NOT NULL AND country != '' AND country != 'Worldwide' {sample_filter}
    GROUP BY country
    ORDER BY total_jobs DESC;
    """
    rows = cursor.execute(sql).fetchall()

    results = []
    for r in rows:
        tot = r["total_jobs"]
        rem = r["remote_jobs"] or 0
        rem_pct = round((rem / tot) * 100, 1) if tot > 0 else 0.0

        comp_rows = cursor.execute(
            f"SELECT company_name, COUNT(*) as cnt FROM jobs WHERE country = ? {sample_filter} GROUP BY company_name ORDER BY cnt DESC LIMIT 4",
            (r["country"],)
        ).fetchall()
        comps = [cr["company_name"].strip() for cr in comp_rows if cr["company_name"] and cr["company_name"].strip()]

        results.append({
            "country": r["country"],
            "total_jobs": tot,
            "remote_jobs": rem,
            "remote_pct": rem_pct,
            "visa_sponsorship_jobs": r["visa_jobs"] or 0,
            "avg_salary_usd": round(r["avg_min_usd"], 0) if r["avg_min_usd"] else None,
            "top_companies": comps
        })

    conn.close()
    return results

def set_job_status(
    job_id: str,
    status: str,
    notes: str = "",
    score: float = 0.0,
    application_date: Optional[str] = None,
    interview_date: Optional[str] = None,
    recruiter_info: str = "",
    followup_date: Optional[str] = None,
    owner_id: str = "default",
    require_existing_job: bool = True
):
    """Save or update per-user application status across the 8 validated stages."""
    if status not in VALID_TRACKER_STAGES:
        raise ValueError(f"Invalid tracker status '{status}'. Must be one of: {', '.join(VALID_TRACKER_STAGES)}")
    if score < 0.0 or score > 1.0:
        raise ValueError("Tracker score must be between 0.0 and 1.0.")

    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    now_str = datetime.now(timezone.utc).isoformat()

    job_row = cursor.execute("SELECT id, title, company_name, country, location, workplace_type, salary_text, apply_url, source FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if require_existing_job and not job_row:
        conn.close()
        raise ValueError(f"Job '{job_id}' does not exist in catalog.")

    snapshot = json.dumps({
        "title": job_row["title"] if job_row else None,
        "company_name": job_row["company_name"] if job_row else None,
        "country": job_row["country"] if job_row else None,
        "location": job_row["location"] if job_row else None,
        "workplace_type": job_row["workplace_type"] if job_row else None,
        "salary_text": job_row["salary_text"] if job_row else None,
        "apply_url": job_row["apply_url"] if job_row else None,
        "source": job_row["source"] if job_row else None,
    })

    prev_row = cursor.execute(
        "SELECT status FROM tracker_entries WHERE owner_id = ? AND job_id = ?",
        (owner_id, job_id)
    ).fetchone()
    prev_status = prev_row["status"] if prev_row else None

    cursor.execute("""
    INSERT INTO tracker_entries (
        owner_id, job_id, status, notes, score, application_date, interview_date,
        recruiter_info, followup_date, job_snapshot, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(owner_id, job_id) DO UPDATE SET
        status=excluded.status,
        notes=excluded.notes,
        score=excluded.score,
        application_date=COALESCE(excluded.application_date, tracker_entries.application_date),
        interview_date=COALESCE(excluded.interview_date, tracker_entries.interview_date),
        recruiter_info=excluded.recruiter_info,
        followup_date=excluded.followup_date,
        job_snapshot=CASE WHEN excluded.job_snapshot != '{}' THEN excluded.job_snapshot ELSE tracker_entries.job_snapshot END,
        updated_at=excluded.updated_at;
    """, (owner_id, job_id, status, notes, score, application_date, interview_date, recruiter_info, followup_date, snapshot, now_str))

    if prev_status != status:
        cursor.execute("""
        INSERT INTO tracker_history (owner_id, job_id, from_status, to_status, notes, changed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """, (owner_id, job_id, prev_status, status, notes, now_str))

    conn.commit()
    conn.close()

def delete_tracked_job(job_id: str, owner_id: str = "default") -> bool:
    """Remove a tracked job for the given owner."""
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM tracker_entries WHERE owner_id = ? AND job_id = ?", (owner_id, job_id))
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted

def get_tracker_history(job_id: Optional[str] = None, owner_id: str = "default") -> List[Dict[str, Any]]:
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    if job_id:
        rows = cursor.execute(
            "SELECT * FROM tracker_history WHERE owner_id = ? AND job_id = ? ORDER BY changed_at DESC",
            (owner_id, job_id)
        ).fetchall()
    else:
        rows = cursor.execute(
            "SELECT * FROM tracker_history WHERE owner_id = ? ORDER BY changed_at DESC LIMIT 100",
            (owner_id,)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def get_tracked_jobs(owner_id: str = "default") -> List[Dict[str, Any]]:
    """Retrieve user tracked pipeline across all 8 stages for the given owner."""
    init_db()
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("""
    SELECT t.job_id, t.owner_id, t.status, t.notes, t.score, t.application_date, t.interview_date,
           t.recruiter_info, t.followup_date, t.job_snapshot, t.updated_at,
           j.title, j.company_name, j.country, j.location, j.workplace_type, j.salary_text, j.apply_url, j.source
    FROM tracker_entries t
    LEFT JOIN jobs j ON t.job_id = j.id
    WHERE t.owner_id = ?
    ORDER BY t.updated_at DESC;
    """, (owner_id,))
    rows = cursor.fetchall()
    conn.close()

    results = []
    for r in rows:
        d = dict(r)
        snap = {}
        try:
            snap = json.loads(d.pop("job_snapshot") or "{}")
        except Exception:
            snap = {}
        for field in ["title", "company_name", "country", "location", "workplace_type", "salary_text", "apply_url", "source"]:
            if not d.get(field) and snap.get(field):
                d[field] = snap[field]
        d["id"] = d["job_id"]
        d["tracker_score"] = d["score"]
        results.append(d)
    return results

# ==================== ALERT SUBSCRIPTIONS & MATCHES ====================

def list_alert_subscriptions(owner_id: Optional[str] = "default") -> List[Dict[str, Any]]:
    init_db()
    conn = get_connection()
    if owner_id is None:
        rows = conn.cursor().execute("SELECT * FROM alert_subscriptions ORDER BY id DESC").fetchall()
    else:
        rows = conn.cursor().execute(
            "SELECT * FROM alert_subscriptions WHERE owner_id = ? ORDER BY id DESC",
            (owner_id,)
        ).fetchall()
    conn.close()
    results = []
    for r in rows:
        d = dict(r)
        d["remote_only"] = bool(d.get("remote_only"))
        d["international_only"] = bool(d.get("international_only"))
        d["is_active"] = bool(d.get("is_active", 1))
        results.append(d)
    return results

def create_alert_subscription(
    title: str,
    query: str = "",
    country: str = "Worldwide",
    remote_only: bool = True,
    international_only: bool = False,
    experience_level: str = "Any",
    notify_channel: str = "none",
    notify_target: str = "",
    owner_id: str = "default"
) -> Dict[str, Any]:
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    now_str = datetime.now(timezone.utc).isoformat()
    unsub_token = uuid.uuid4().hex
    cursor.execute("""
    INSERT INTO alert_subscriptions (
        owner_id, title, query, country, remote_only, international_only,
        experience_level, notify_channel, notify_target, unsubscribe_token,
        is_active, created_at, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
    """, (
        owner_id, title.strip(), query.strip(), country.strip(),
        1 if remote_only else 0, 1 if international_only else 0,
        experience_level, notify_channel, notify_target.strip(), unsub_token,
        now_str, now_str
    ))
    sub_id = cursor.lastrowid
    conn.commit()
    row = cursor.execute("SELECT * FROM alert_subscriptions WHERE id = ?", (sub_id,)).fetchone()
    conn.close()
    d = dict(row)
    d["remote_only"] = bool(d["remote_only"])
    d["international_only"] = bool(d["international_only"])
    d["is_active"] = bool(d["is_active"])
    return d

def mark_subscription_notified(sub_id: int):
    init_db()
    conn = get_connection()
    now_str = datetime.now(timezone.utc).isoformat()
    conn.cursor().execute("UPDATE alert_subscriptions SET last_notified_at = ? WHERE id = ?", (now_str, sub_id))
    conn.commit()
    conn.close()

def unsubscribe_by_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    row = cursor.execute("SELECT * FROM alert_subscriptions WHERE unsubscribe_token = ?", (token,)).fetchone()
    if not row:
        conn.close()
        return None
    now_str = datetime.now(timezone.utc).isoformat()
    cursor.execute(
        "UPDATE alert_subscriptions SET is_active = 0, updated_at = ? WHERE id = ?",
        (now_str, row["id"])
    )
    conn.commit()
    updated = cursor.execute("SELECT * FROM alert_subscriptions WHERE id = ?", (row["id"],)).fetchone()
    conn.close()
    d = dict(updated)
    d["remote_only"] = bool(d["remote_only"])
    d["international_only"] = bool(d["international_only"])
    d["is_active"] = bool(d["is_active"])
    return d

def mark_alert_matches_read(owner_id: str = "default") -> int:
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE alert_matches SET is_read = 1 WHERE owner_id = ? AND is_read = 0", (owner_id,))
    updated = cursor.rowcount
    conn.commit()
    conn.close()
    return updated

def update_alert_subscription(sub_id: int, is_active: Optional[bool] = None, title: Optional[str] = None, owner_id: str = "default") -> Optional[Dict[str, Any]]:
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    row = cursor.execute("SELECT * FROM alert_subscriptions WHERE id = ? AND owner_id = ?", (sub_id, owner_id)).fetchone()
    if not row:
        conn.close()
        return None
    new_active = (1 if is_active else 0) if is_active is not None else row["is_active"]
    new_title = title.strip() if title else row["title"]
    now_str = datetime.now(timezone.utc).isoformat()
    cursor.execute(
        "UPDATE alert_subscriptions SET is_active = ?, title = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
        (new_active, new_title, now_str, sub_id, owner_id)
    )
    conn.commit()
    updated = cursor.execute("SELECT * FROM alert_subscriptions WHERE id = ?", (sub_id,)).fetchone()
    conn.close()
    d = dict(updated)
    d["remote_only"] = bool(d["remote_only"])
    d["international_only"] = bool(d["international_only"])
    d["is_active"] = bool(d["is_active"])
    return d

def delete_alert_subscription(sub_id: int, owner_id: str = "default") -> bool:
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM alert_subscriptions WHERE id = ? AND owner_id = ?", (sub_id, owner_id))
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted

def list_alert_matches(owner_id: str = "default", limit: int = 50) -> List[Dict[str, Any]]:
    init_db()
    conn = get_connection()
    rows = conn.cursor().execute(
        "SELECT * FROM alert_matches WHERE owner_id = ? ORDER BY matched_at DESC LIMIT ?",
        (owner_id, limit)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]

def record_alert_match(
    job_id: str,
    title: str,
    company: str,
    category: str,
    score: float,
    explanation: str,
    salary: str,
    apply_url: str,
    subscription_id: Optional[int] = None,
    owner_id: str = "default"
) -> bool:
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    now_str = datetime.now(timezone.utc).isoformat()
    cursor.execute("""
    INSERT OR IGNORE INTO alert_matches (subscription_id, owner_id, job_id, title, company, category, score, explanation, salary, apply_url, matched_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (subscription_id, owner_id, job_id, title, company, category, score, explanation, salary, apply_url, now_str))
    inserted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return inserted

def backfill_experience_levels() -> int:
    """Re-classify existing jobs whose experience_level was corrupted or defaulted."""
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    rows = cursor.execute("SELECT id, title, job_context, min_exp, max_exp, experience_level FROM jobs").fetchall()
    updated = 0
    for r in rows:
        has_pos_exp = r["min_exp"] is not None and r["min_exp"] > 0
        exp_req = ExperienceRequirement(
            min_years=r["min_exp"] if has_pos_exp else None,
            max_years=r["max_exp"],
            raw_text=f"{r['min_exp']}y+" if has_pos_exp else ""
        )
        new_lvl = classify_experience_level(exp_req, r["title"] or "", r["job_context"] or "")
        if new_lvl != r["experience_level"]:
            cursor.execute("UPDATE jobs SET experience_level = ? WHERE id = ?", (new_lvl, r["id"]))
            updated += 1
    conn.commit()
    conn.close()
    return updated

def backfill_salaries_and_regions() -> int:
    """Re-normalize canonical annual salaries and region tags for existing SQLite rows."""
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    rows = cursor.execute("SELECT id, source, country, region, currency, salary_text, salary_disclosed FROM jobs").fetchall()
    updated = 0
    for r in rows:
        new_country = "Bangladesh" if r["source"] == "BDJobs" else r["country"]
        new_region = COUNTRY_REGIONS.get(new_country, r["region"] or "Worldwide") if new_country and new_country != "Worldwide" else (r["region"] or "Worldwide")
        sal_changed = False
        sal_info = None
        if r["salary_disclosed"] and r["salary_text"]:
            sal_info = parse_salary(r["salary_text"], r["currency"] or ("BDT" if new_country == "Bangladesh" else "USD"))
            sal_changed = sal_info.disclosed

        if new_country != r["country"] or new_region != r["region"] or sal_changed:
            if sal_changed and sal_info:
                cursor.execute(
                    """
                    UPDATE jobs SET country = ?, region = ?, currency = ?, salary_period = ?,
                    min_salary = ?, max_salary = ?, salary_usd_min = ?, salary_usd_max = ?,
                    salary_bdt_min = ?, salary_bdt_max = ? WHERE id = ?
                    """,
                    (
                        new_country, new_region, sal_info.currency, sal_info.period,
                        sal_info.min_salary, sal_info.max_salary,
                        sal_info.salary_usd_min, sal_info.salary_usd_max,
                        sal_info.salary_bdt_min, sal_info.salary_bdt_max, r["id"]
                    )
                )
            else:
                cursor.execute("UPDATE jobs SET country = ?, region = ? WHERE id = ?", (new_country, new_region, r["id"]))
            updated += 1
    conn.commit()
    conn.close()
    return updated

def expire_stale_jobs(max_age_days: int = 90) -> int:
    """Remove untracked jobs that are well past deadline or older than max_age_days."""
    init_db()
    conn = get_connection()
    cursor = conn.cursor()
    now = datetime.now(timezone.utc)
    cutoff_pub = (now - timedelta(days=max_age_days)).isoformat()
    cutoff_dead = (now - timedelta(days=7)).isoformat()
    cursor.execute("""
    DELETE FROM jobs
    WHERE id NOT IN (SELECT job_id FROM tracker_entries)
      AND (
          (deadline IS NOT NULL AND deadline != '' AND deadline < ?)
          OR (publish_date IS NOT NULL AND publish_date != '' AND publish_date < ?)
      )
    """, (cutoff_dead, cutoff_pub))
    removed = cursor.rowcount
    conn.commit()
    conn.close()
    return removed

def _compute_salary_summary(mids: List[float]) -> Dict[str, Any]:
    if not mids:
        return {"sample_size": 0, "mean": 0, "median": 0, "p25": 0, "p75": 0, "low_sample_warning": True}
    sorted_vals = sorted(mids)
    n = len(sorted_vals)
    p25 = sorted_vals[max(0, int(0.25 * (n - 1)))]
    p75 = sorted_vals[min(n - 1, int(0.75 * (n - 1)))]
    return {
        "sample_size": n,
        "mean": round(sum(sorted_vals) / n),
        "median": round(statistics.median(sorted_vals)),
        "p25": round(p25),
        "p75": round(p75),
        "low_sample_warning": n < 10
    }

def get_market_analytics(category_id: Optional[int] = None, include_sample: bool = False) -> Dict[str, Any]:
    """Calculate real salary transparency, canonical median/percentiles, and employer volumes."""
    init_db()
    conn = get_connection()
    cursor = conn.cursor()

    clauses = ["COALESCE(is_user_submitted, 0) = 0"]
    params: List[Any] = []
    if not include_sample:
        clauses.append("COALESCE(is_sample, 0) = 0")
    if category_id:
        clauses.append("category_id = ?")
        params.append(category_id)

    where_sql = " WHERE " + " AND ".join(clauses)

    total_jobs = cursor.execute(f"SELECT COUNT(*) FROM jobs{where_sql}", params).fetchone()[0]

    if total_jobs == 0:
        conn.close()
        return {
            "total_jobs_tracked": 0,
            "total_openings": 0,
            "transparency_rate": 0.0,
            "salary_stats": {"disclosed_pct": 0.0, "avg_salary": 0, "median_salary": 0, "sample_size": 0},
            "median_salary_bdt": 0,
            "avg_salary_bdt": 0,
            "bdt_local_monthly": {"sample_size": 0, "mean": 0, "median": 0, "p25": 0, "p75": 0},
            "usd_remote_annual": {"sample_size": 0, "mean": 0, "median": 0, "p25": 0, "p75": 0},
            "top_companies": [],
            "top_hiring_companies": [],
            "experience_breakdown": {},
            "experience_distribution": {}
        }

    disclosed_jobs = cursor.execute(f"SELECT COUNT(*) FROM jobs{where_sql} AND salary_disclosed = 1", params).fetchone()[0]
    transparency_rate = round((disclosed_jobs / total_jobs) * 100, 1) if total_jobs > 0 else 0.0

    sal_rows = cursor.execute(
        f"""
        SELECT currency, salary_bdt_min, salary_bdt_max, salary_usd_min, salary_usd_max, min_salary, max_salary, salary_period, country, workplace_type
        FROM jobs{where_sql} AND salary_disclosed = 1
        """,
        params
    ).fetchall()

    annual_bdt_mids: List[float] = []
    local_bdt_monthly_mids: List[float] = []
    remote_usd_annual_mids: List[float] = []

    for r in sal_rows:
        bmin = r["salary_bdt_min"]
        bmax = r["salary_bdt_max"] or bmin
        if bmin is not None:
            annual_bdt_mids.append((bmin + bmax) / 2.0)

        umin = r["salary_usd_min"]
        umax = r["salary_usd_max"] or umin
        if (r["currency"] or "").upper() == "BDT" and r["min_salary"]:
            mmin = r["min_salary"]
            mmax = r["max_salary"] or mmin
            mid_val = (mmin + mmax) / 2.0
            if (r["salary_period"] or "Monthly").lower() == "annual":
                mid_val /= 12.0
            local_bdt_monthly_mids.append(mid_val)
        elif umin is not None and ((r["currency"] or "").upper() != "BDT"):
            usd_mid = (umin + umax) / 2.0
            if usd_mid >= 3000:
                remote_usd_annual_mids.append(usd_mid)

    bdt_local_summary = _compute_salary_summary(local_bdt_monthly_mids)
    overall_bdt_annual = _compute_salary_summary(annual_bdt_mids)
    # Keep headline BDT avg/median/p25/p75 on the same canonical local BDT monthly basis when available
    if bdt_local_summary["sample_size"] > 0:
        avg_monthly_bdt = bdt_local_summary["mean"]
        median_monthly_bdt = bdt_local_summary["median"]
        p25_monthly_bdt = bdt_local_summary["p25"]
        p75_monthly_bdt = bdt_local_summary["p75"]
        sal_sample_size = bdt_local_summary["sample_size"]
    else:
        avg_monthly_bdt = round(overall_bdt_annual["mean"] / 12.0) if overall_bdt_annual["sample_size"] else 0
        median_monthly_bdt = round(overall_bdt_annual["median"] / 12.0) if overall_bdt_annual["sample_size"] else 0
        p25_monthly_bdt = round(overall_bdt_annual["p25"] / 12.0) if overall_bdt_annual["sample_size"] else 0
        p75_monthly_bdt = round(overall_bdt_annual["p75"] / 12.0) if overall_bdt_annual["sample_size"] else 0
        sal_sample_size = overall_bdt_annual["sample_size"]

    top_companies = [
        {"company": r["company_name"], "openings": r["cnt"]}
        for r in cursor.execute(
            f"SELECT company_name, COUNT(*) as cnt FROM jobs{where_sql} GROUP BY company_name ORDER BY cnt DESC LIMIT 5",
            params
        ).fetchall()
    ]

    exp_dist = {
        (r["experience_level"] or "Unknown"): r["cnt"]
        for r in cursor.execute(
            f"SELECT experience_level, COUNT(*) as cnt FROM jobs{where_sql} GROUP BY experience_level",
            params
        ).fetchall()
    }

    conn.close()

    return {
        "total_jobs_tracked": total_jobs,
        "total_openings": total_jobs,
        "transparency_rate": transparency_rate,
        "salary_stats": {
            "disclosed_pct": transparency_rate,
            "avg_salary": avg_monthly_bdt,
            "median_salary": median_monthly_bdt,
            "sample_size": sal_sample_size,
            "low_sample_warning": sal_sample_size < 10,
            "p25_monthly_bdt": p25_monthly_bdt,
            "p75_monthly_bdt": p75_monthly_bdt
        },
        "median_salary_bdt": median_monthly_bdt,
        "avg_salary_bdt": avg_monthly_bdt,
        "bdt_local_monthly": bdt_local_summary,
        "usd_remote_annual": _compute_salary_summary(remote_usd_annual_mids),
        "top_companies": top_companies,
        "top_hiring_companies": top_companies,
        "experience_breakdown": exp_dist,
        "experience_distribution": exp_dist
    }


def get_bangladesh_market_analytics() -> Dict[str, Any]:
    """
    2.7 Bangladesh Market Slice:
    Aggregates local Bangladesh postings (BDJobs & BD locations) vs Worldwide Remote-Eligible jobs
    from the live SQLite catalog, including category breakdown, experience bands, and canonical salaries.
    """
    init_db()
    conn = get_connection()
    cursor = conn.cursor()

    base_filter = "COALESCE(is_sample, 0) = 0 AND COALESCE(is_user_submitted, 0) = 0"
    bd_filter = f"{base_filter} AND (country = 'Bangladesh' OR source = 'BDJobs')"
    remote_elig_filter = f"{base_filter} AND workplace_type = 'Remote' AND (remote_policy = 'Worldwide' OR accepts_international = 1)"

    bd_total = cursor.execute(f"SELECT COUNT(*) FROM jobs WHERE {bd_filter}").fetchone()[0]
    remote_elig_total = cursor.execute(f"SELECT COUNT(*) FROM jobs WHERE {remote_elig_filter}").fetchone()[0]

    bd_cat_rows = cursor.execute(
        f"""
        SELECT COALESCE(category_name, 'Other') as category_name, COUNT(*) as cnt
        FROM jobs WHERE {bd_filter}
        GROUP BY category_name ORDER BY cnt DESC LIMIT 8
        """
    ).fetchall()
    top_categories = [{"category": r["category_name"], "openings": r["cnt"]} for r in bd_cat_rows]

    bd_exp_rows = cursor.execute(
        f"""
        SELECT COALESCE(experience_level, 'Unknown') as exp_level, COUNT(*) as cnt
        FROM jobs WHERE {bd_filter}
        GROUP BY exp_level ORDER BY cnt DESC
        """
    ).fetchall()
    exp_breakdown = {r["exp_level"]: r["cnt"] for r in bd_exp_rows}

    bd_comp_rows = cursor.execute(
        f"""
        SELECT company_name, COUNT(*) as cnt
        FROM jobs WHERE {bd_filter}
        GROUP BY company_name ORDER BY cnt DESC LIMIT 6
        """
    ).fetchall()
    top_bd_employers = [{"company": r["company_name"], "openings": r["cnt"]} for r in bd_comp_rows]

    bd_sal_rows = cursor.execute(
        f"""
        SELECT salary_bdt_min, salary_bdt_max
        FROM jobs WHERE {bd_filter} AND salary_disclosed = 1 AND salary_bdt_min IS NOT NULL
        """
    ).fetchall()
    bd_monthly_mids = [
        ((r["salary_bdt_min"] + (r["salary_bdt_max"] or r["salary_bdt_min"])) / 2.0) / 12.0
        for r in bd_sal_rows
    ]

    rem_sal_rows = cursor.execute(
        f"""
        SELECT salary_usd_min, salary_usd_max
        FROM jobs WHERE {remote_elig_filter} AND salary_disclosed = 1 AND salary_usd_min IS NOT NULL
        """
    ).fetchall()
    rem_usd_mids = [
        (r["salary_usd_min"] + (r["salary_usd_max"] or r["salary_usd_min"])) / 2.0
        for r in rem_sal_rows
        if (r["salary_usd_min"] + (r["salary_usd_max"] or r["salary_usd_min"])) / 2.0 >= 3000
    ]

    conn.close()

    return {
        "local_bd_openings": bd_total,
        "worldwide_remote_eligible_openings": remote_elig_total,
        "bd_local_monthly_bdt": _compute_salary_summary(bd_monthly_mids),
        "remote_eligible_annual_usd": _compute_salary_summary(rem_usd_mids),
        "top_categories": top_categories,
        "experience_breakdown": exp_breakdown,
        "top_employers": top_bd_employers,
        "generated_at": datetime.now(timezone.utc).isoformat()
    }


def get_company_live_openings(company_name: str, limit: int = 25) -> List[NormalizedJob]:
    """2.9 Fetch real non-sample live openings for a specific company from SQLite."""
    init_db()
    conn = get_connection()
    esc = _escape_like(company_name.strip())
    rows = conn.cursor().execute(
        """
        SELECT * FROM jobs
        WHERE COALESCE(is_sample, 0) = 0
          AND COALESCE(is_user_submitted, 0) = 0
          AND (LOWER(company_name) = LOWER(?) OR company_name LIKE ? ESCAPE '\\')
        ORDER BY publish_date DESC, rowid DESC
        LIMIT ?
        """,
        (company_name.strip(), f"%{esc}%", max(1, min(limit, 50)))
    ).fetchall()
    conn.close()
    return [row_to_normalized_job(r, "Bangladesh") for r in rows]
