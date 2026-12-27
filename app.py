import os
import re
import json
import logging
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import List, Optional, Dict, Any, Literal
from fastapi import FastAPI, Query, HTTPException, Request, Header
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

from core.models import UserProfile, ScoringWeights, ScoredJob, NormalizedJob
from core.db import (
    init_db, upsert_jobs, set_job_status, get_tracked_jobs, delete_tracked_job,
    get_tracker_history, get_market_analytics, search_global_jobs,
    search_global_jobs_with_diagnostics, get_country_explorer_stats,
    get_connection, row_to_normalized_job, get_job_by_id,
    list_alert_subscriptions, create_alert_subscription, update_alert_subscription,
    delete_alert_subscription, list_alert_matches, unsubscribe_by_token,
    mark_alert_matches_read, backfill_experience_levels,
    backfill_salaries_and_regions, expire_stale_jobs,
    get_bangladesh_market_analytics, get_company_live_openings,
    VALID_TRACKER_STAGES
)
from core.notifier import evaluate_and_notify
from core.resume_parser import parse_resume_text, analyze_job_skill_gap
from core.source_registry import source_registry
from ingestion.pipeline import ingestion_pipeline
from core.normalizer import EXCHANGE_RATES_TO_USD, EXCHANGE_RATE_METADATA, evaluate_candidate_eligibility
from core.timezone_engine import feasibility_engine, FlexibilityTier
from core.apply_resolver import apply_resolver, ApplicationResolution
from ingestion.bdjobs_client import BDJobsClient
from ingestion.public_portals import fetch_sample_partner_jobs, fetch_all_partner_jobs
from ingestion.linkedin_parser import parse_pasted_linkedin_text
from ingestion.facebook_parser import parse_pasted_facebook_text
from ingestion.aggregator import global_aggregator
from ingestion.global_connectors import CuratedCompaniesConnector
from scoring.scorer import JobScorer

from fastapi.middleware.cors import CORSMiddleware

logger = logging.getLogger(__name__)

def _get_allowed_origins() -> List[str]:
    env_val = os.environ.get("JOB_ANALYZER_CORS_ORIGINS", "")
    if env_val.strip():
        return [o.strip() for o in env_val.split(",") if o.strip()]
    return [
        "https://job-analyzer-pi.vercel.app",
        "https://job-analyzer-s3wi.onrender.com",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]

# Simple in-memory sliding-window rate limiter for write/ingest endpoints
_RATE_BUCKETS: Dict[str, List[float]] = defaultdict(list)
_RATE_LOCK = threading.Lock()

def _check_rate_limit(request: Request, bucket: str, max_requests: int = 30, window_seconds: int = 60):
    if os.environ.get("JOB_ANALYZER_TESTING") == "1" and os.environ.get("JOB_ANALYZER_ENFORCE_RATELIMIT") != "1":
        return
    client_ip = request.client.host if request.client else "unknown"
    key = f"{bucket}:{client_ip}"
    now = time.time()
    with _RATE_LOCK:
        hits = [t for t in _RATE_BUCKETS[key] if now - t < window_seconds]
        if len(hits) >= max_requests:
            raise HTTPException(status_code=429, detail="Too many requests. Please slow down.")
        hits.append(now)
        _RATE_BUCKETS[key] = hits

def _resolve_owner_id(request: Request) -> str:
    raw = request.headers.get("X-User-Id") or request.cookies.get("ja_uid") or "default"
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "", raw)[:64]
    return cleaned or "default"

def _require_admin_key(x_admin_key: Optional[str]):
    expected = os.environ.get("JOB_ANALYZER_ADMIN_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=403, detail="Admin ingestion endpoint is locked (JOB_ANALYZER_ADMIN_KEY not configured).")
    if not x_admin_key or x_admin_key.strip() != expected:
        raise HTTPException(status_code=401, detail="Invalid or missing X-Admin-Key.")

def _background_boot_seed():
    with _BOOT_LOCK:
        try:
            conn = get_connection()
            db_count = conn.cursor().execute("SELECT count(*) FROM jobs WHERE COALESCE(is_sample, 0) = 0").fetchone()[0]
            conn.close()
            if db_count < 50:
                logger.info("[BootSeed] Starting background live job ingestion...")
                summary = ingestion_pipeline.run_pipeline(limit_per_source=25, max_workers=6)
                expire_stale_jobs()
                backfill_experience_levels()
                backfill_salaries_and_regions()
                logger.info(f"[BootSeed] Background ingestion complete: {summary}")
        except Exception as e:
            logger.warning(f"[BootSeed] Background seed error: {e}")

@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    init_db()
    try:
        backfill_experience_levels()
        backfill_salaries_and_regions()
    except Exception as e:
        logger.warning(f"[Startup] DB backfill skipped: {e}")
    if os.environ.get("JOB_ANALYZER_TESTING") != "1" and os.environ.get("JOB_ANALYZER_DISABLE_BOOT_INGEST") != "1":
        t = threading.Thread(target=_background_boot_seed, daemon=True)
        t.start()
    yield

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_VERSION_FILE = os.path.join(BASE_DIR, "VERSION")
try:
    with open(_VERSION_FILE, "r", encoding="utf-8") as _vf:
        APP_VERSION = _vf.read().strip() or "4.1.0"
except Exception:
    APP_VERSION = "4.1.0"

_DISABLE_DOCS = os.environ.get("DISABLE_PUBLIC_DOCS", "0") == "1"
_BOOT_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_REFRESH_CACHE: Dict[str, float] = {}
_REFRESH_TTL_SECONDS = 300

app = FastAPI(
    title="AI Job Market Analytics & Global Career Intelligence",
    version=APP_VERSION,
    docs_url=None if _DISABLE_DOCS else "/docs",
    redoc_url=None if _DISABLE_DOCS else "/redoc",
    openapi_url=None if _DISABLE_DOCS else "/openapi.json",
    lifespan=lifespan
)

app.add_middleware(GZipMiddleware, minimum_size=1000)

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "no-referrer-when-downgrade")
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self' https: data: blob: 'unsafe-inline' 'unsafe-eval'; "
        "connect-src 'self' https: http://localhost:* http://127.0.0.1:*; "
        "script-src 'self' https: 'unsafe-inline' 'unsafe-eval'; "
        "style-src 'self' https: 'unsafe-inline'; "
        "font-src 'self' https: data:; "
        "img-src 'self' https: data: blob:; "
        "frame-ancestors 'self' https://*.vercel.app;"
    )
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_allowed_origins(),
    allow_origin_regex=r"^https://job-analyzer(-[a-z0-9-]+)?\.vercel\.app$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-User-Id", "X-Admin-Key"],
)

TAXONOMY_PATH = os.path.join(BASE_DIR, "data", "taxonomy.json")
STATIC_DIR = os.path.join(BASE_DIR, "static")
ALERTS_PATH = os.path.join(BASE_DIR, "data", "alerts.json")
JOB_ROLES_PATH = os.path.join(BASE_DIR, "data", "job_roles.json")
COMPANIES_PATH = os.path.join(BASE_DIR, "data", "companies.json")
REPORTS_DIR = os.path.join(BASE_DIR, "reports")
FIGURES_DIR = os.path.join(REPORTS_DIR, "figures")
NOTEBOOKS_DIR = os.path.join(BASE_DIR, "notebooks")
SQL_DIR = os.path.join(BASE_DIR, "sql")
POWERBI_DIR = os.path.join(BASE_DIR, "powerbi")
INSIGHTS_PATH = os.path.join(REPORTS_DIR, "market_insights.json")

# Initialize database schema, client & scorer (no blocking network calls at import time)
init_db()
bdjobs_client = BDJobsClient(TAXONOMY_PATH)
scorer = JobScorer()

class LinkedInIngestRequest(BaseModel):
    text: str = Field(..., min_length=20, max_length=20000)
    target_category_id: int = 8
    user_skills: List[str] = []
    user_experience: float = Field(3.0, ge=0.0, le=60.0)

class FacebookIngestRequest(BaseModel):
    text: str = Field(..., min_length=15, max_length=20000)
    target_category_id: int = 8
    user_skills: List[str] = []
    user_experience: float = Field(3.0, ge=0.0, le=60.0)

class TrackJobRequest(BaseModel):
    job_id: str = Field(..., min_length=1, max_length=128)
    status: str = "Saved" # Saved, Planning to Apply, Applied, Interview, Technical Test, Offer, Rejected, Withdrawn
    notes: str = Field("", max_length=4000)
    score: float = Field(0.0, ge=0.0, le=1.0)
    application_date: Optional[str] = None
    interview_date: Optional[str] = None
    recruiter_info: str = Field("", max_length=500)
    followup_date: Optional[str] = None

class CreateAlertRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    query: str = Field("", max_length=200)
    country: str = Field("Worldwide", max_length=100)
    remote_only: bool = True
    international_only: bool = False
    experience_level: str = "Any"
    notify_channel: Literal["none", "email", "telegram"] = "none"
    notify_target: str = Field("", max_length=200)

class UpdateAlertRequest(BaseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    is_active: Optional[bool] = None

class ResumeImportRequest(BaseModel):
    text: str = Field(..., min_length=20, max_length=30000)

class ResolveApplyRequest(BaseModel):
    job_id: str = ""
    apply_url: Optional[str] = None
    title: Optional[str] = ""
    company: Optional[str] = ""
    location: Optional[str] = ""
    skills: Optional[List[str]] = []
    source: Optional[str] = "Global"

class TimezoneFeasibilityRequest(BaseModel):
    candidate_timezone: str = "Asia/Dhaka"
    candidate_utc_offset: Optional[str] = None
    preferred_working_window: List[str] = ["09:00", "18:00"]
    flexibility_tier: str = "MODERATE_EVENING" # STRICT_DAYLIGHT, MODERATE_EVENING, NIGHT_OWL
    employer_timezone: str = "America/New_York"
    employer_core_window: List[str] = ["09:00", "17:00"]
    required_overlap_hours: float = Field(4.0, ge=0.0, le=12.0)
    job_description_text: Optional[str] = Field(None, max_length=10000)

# ==================== TIME-ZONE FEASIBILITY ENDPOINTS ====================

@app.post("/api/feasibility/timezone")
def evaluate_timezone_feasibility(payload: TimezoneFeasibilityRequest):
    """
    Evaluates circadian feasibility, time-zone offset math, and overlap windows.
    Validates timezones, HH:MM windows, overlap range, and flexibility tier.
    """
    try:
        flex_tier = FlexibilityTier(payload.flexibility_tier)
    except Exception:
        valid_tiers = [t.value for t in FlexibilityTier]
        raise HTTPException(
            status_code=422,
            detail=f"Invalid flexibility_tier '{payload.flexibility_tier}'. Must be one of: {', '.join(valid_tiers)}"
        )

    if len(payload.preferred_working_window) < 2 or len(payload.employer_core_window) < 2:
        raise HTTPException(status_code=422, detail="Working windows must include [start, end] in HH:MM format.")

    cand_win = (payload.preferred_working_window[0], payload.preferred_working_window[1])
    emp_win = (payload.employer_core_window[0], payload.employer_core_window[1])

    try:
        return feasibility_engine.evaluate(
            candidate_timezone=payload.candidate_timezone,
            candidate_preferred_window=cand_win,
            flexibility_tier=flex_tier,
            employer_timezone=payload.employer_timezone,
            employer_core_window=emp_win,
            required_overlap_hours=payload.required_overlap_hours,
            job_description_text=payload.job_description_text
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

@app.get("/api/feasibility/job/{job_id}")
def evaluate_job_timezone_feasibility(
    job_id: str,
    candidate_timezone: str = Query("Asia/Dhaka"),
    flexibility_tier: str = Query("MODERATE_EVENING"),
    required_overlap: float = Query(4.0, ge=0.0, le=12.0)
):
    """Evaluate time-zone feasibility for a specific job in the catalog against candidate timezone."""
    try:
        flex_enum = FlexibilityTier(flexibility_tier)
    except Exception:
        valid_tiers = [t.value for t in FlexibilityTier]
        raise HTTPException(
            status_code=422,
            detail=f"Invalid flexibility_tier '{flexibility_tier}'. Must be one of: {', '.join(valid_tiers)}"
        )

    init_db()
    conn = get_connection()
    row = conn.cursor().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()

    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = row_to_normalized_job(row, "Bangladesh")

    country_to_tz = {
        "United States": "America/New_York",
        "Germany": "Europe/Berlin",
        "United Kingdom": "Europe/London",
        "India": "Asia/Kolkata",
        "Singapore": "Asia/Singapore",
        "Japan": "Asia/Tokyo",
        "Australia": "Australia/Sydney",
        "Canada": "America/Toronto",
        "United Arab Emirates": "Asia/Dubai",
        "Bangladesh": "Asia/Dhaka"
    }
    emp_tz = country_to_tz.get(job.country, "America/New_York")
    if job.workplace_type == "Remote" and job.country == "Bangladesh":
        ctx_lower = f"{job.title} {job.job_context}".lower()
        if "us" in ctx_lower or "night shift" in ctx_lower or "est" in ctx_lower or "edt" in ctx_lower:
            emp_tz = "America/New_York"

    try:
        return feasibility_engine.evaluate(
            candidate_timezone=candidate_timezone,
            flexibility_tier=flex_enum,
            employer_timezone=emp_tz,
            required_overlap_hours=required_overlap,
            job_description_text=f"{job.title} {job.job_context}"
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

# ==================== GLOBAL DISCOVERY ENDPOINTS ====================

def _slim_scored_dicts(ranked: List[ScoredJob], max_ctx: int = 350) -> List[Dict[str, Any]]:
    """Serialize ScoredJob list while truncating verbose job descriptions for lean list payloads."""
    out: List[Dict[str, Any]] = []
    for r in ranked:
        d = r.model_dump()
        ctx = d.get("job", {}).get("job_context")
        if isinstance(ctx, str) and len(ctx) > max_ctx:
            d["job"]["job_context"] = ctx[:max_ctx].rstrip() + "..."
        out.append(d)
    return out


def _build_demo_sample_jobs(
    q_val: Optional[str],
    country_val: Optional[str],
    cat_id: Optional[int],
    workplace_val: Optional[str],
    limit_val: int,
) -> List[NormalizedJob]:
    """Build deterministic in-memory sample listings strictly when ?demo=true is active."""
    sample_pool: List[NormalizedJob] = []
    try:
        curated = CuratedCompaniesConnector().fetch_jobs(
            query=q_val,
            country=country_val,
            remote_only=(workplace_val == "Remote"),
            limit=max(10, min(limit_val, 30)),
        )
        sample_pool.extend(curated)
    except Exception:
        pass
    if not country_val or country_val.lower() in {"bangladesh", "worldwide", "all"}:
        try:
            partners = fetch_all_partner_jobs()
            for pj in partners:
                if cat_id and pj.category_id != cat_id:
                    continue
                if workplace_val and pj.workplace_type != workplace_val:
                    continue
                if q_val:
                    ql = q_val.lower()
                    hay = f"{pj.title} {pj.company.name} {' '.join(pj.skills_required)}".lower()
                    if ql not in hay:
                        continue
                sample_pool.append(pj)
        except Exception:
            pass
    for sj in sample_pool:
        sj.is_sample = True
    return sample_pool[:20]


def _reconcile_source_health() -> tuple[Dict[str, Any], List[Dict[str, str]]]:
    """Align /api/global/search source_health with source_registry ground truth."""
    summary = source_registry.get_health_summary()
    health: Dict[str, Any] = {
        "_summary": {
            "total_registered_sources": summary["total_registered_sources"],
            "active_sources_count": summary["active_sources_count"],
            "partial_sources_count": summary["partial_sources_count"],
            "unavailable_sources_count": summary["unavailable_sources_count"],
            "error_sources_count": summary["error_sources_count"],
        }
    }
    unavail_list: List[Dict[str, str]] = []
    agg_health = global_aggregator.get_source_health()
    for s in source_registry.get_all_sources():
        key = s.name
        if s.status in ("ACTIVE", "PARTIAL"):
            health[key] = {
                "status": "online" if s.status == "ACTIVE" else "partial",
                "message": f"{s.jobs_found} jobs indexed" if s.jobs_found else "Active feed",
            }
        elif key in agg_health and agg_health[key].get("status") == "online":
            health[key] = agg_health[key]
        else:
            health[key] = {
                "status": "unavailable" if s.status == "UNAVAILABLE" else s.status.lower(),
                "message": s.last_error or "Not enabled in live crawler runtime",
            }
            unavail_list.append({
                "source": key,
                "reason": s.last_error or "Feed not active in current environment",
            })
    return health, unavail_list


@app.get("/api/sources/health")
def get_sources_health():
    """
    Developer & Admin Source Health Diagnostic Dashboard.
    Reports real health status, jobs retrieved, deduplicated, and live DB counts.
    """
    summary = source_registry.get_health_summary()
    try:
        conn = get_connection()
        live_db_count = conn.cursor().execute(
            "SELECT COUNT(*) FROM jobs WHERE COALESCE(is_sample, 0) = 0"
        ).fetchone()[0]
        conn.close()
    except Exception:
        live_db_count = 0
    summary["live_db_jobs_count"] = live_db_count
    summary["count_note"] = (
        "total_jobs_ingested counts cumulative raw records fetched across crawler runs before cross-source deduplication and deadline expiry; live_db_jobs_count is the active deduplicated catalog."
    )
    return summary

@app.post("/api/ingest/run")
def run_ingestion_job(
    request: Request,
    limit: int = Query(60, ge=1, le=100, description="Limit per source (1-100)"),
    workers: int = Query(8, ge=1, le=12, description="Worker threads (1-12)"),
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key")
):
    """
    Admin-authenticated trigger for concurrent live ingestion pipeline across registered sources.
    """
    _require_admin_key(x_admin_key)
    _check_rate_limit(request, "ingest_run", max_requests=10, window_seconds=60)
    summary = ingestion_pipeline.run_pipeline(limit_per_source=limit, max_workers=workers)
    return {"status": "success", "summary": summary}

@app.get("/api/global/search")
@app.get("/api/jobs/global")
def search_jobs(
    request: Request,
    q: Optional[str] = Query(None, max_length=200, description="Keywords: title, skills, or company"),
    category_id: Optional[int] = Query(None, description="BDJobs Category ID"),
    country: Optional[str] = Query(None, max_length=100, description="Target country e.g. Bangladesh, Germany, United States, India"),
    workplace_type: Optional[str] = Query(None, description="Remote, Hybrid, On-site"),
    remote_policy: Optional[str] = Query(None, description="Worldwide, Regional, Country-Restricted"),
    experience_level: Optional[str] = Query(None, description="Internship, Entry Level, Junior, Mid Level, Senior, Lead / Principal"),
    employment_type: Optional[str] = Query(None, description="Full-time, Part-time, Contract, Freelance, Internship"),
    visa_sponsorship: Optional[bool] = Query(None, description="True if visa sponsorship required"),
    candidate_origin: str = Query("Bangladesh", max_length=100, description="Applicant home country"),
    skills: Optional[str] = Query(None, max_length=400, description="Comma-separated skills"),
    experience: float = Query(3.0, ge=0.0, le=60.0, description="Applicant experience years"),
    freshness_days: Optional[int] = Query(None, ge=1, le=365, description="Freshness filter in days (1, 3, 7, 14, 30)"),
    refresh_live: bool = Query(False, description="Force refresh from live sources"),
    sort_by: str = Query("recent", description="Sort by: recent, salary_desc, salary_asc, deadline"),
    source: Optional[str] = Query(None, max_length=100, description="Source board e.g. Remote OK, Indeed, BDJobs"),
    min_salary: Optional[float] = Query(None, ge=0, description="Minimum salary threshold"),
    max_salary: Optional[float] = Query(None, ge=0, description="Maximum salary threshold"),
    salary_currency: str = Query("BDT", description="Salary currency (BDT or USD)"),
    salary_period: str = Query("Monthly", description="Salary period (Monthly or Annual)"),
    demo: bool = Query(False, description="Include sample/demo listings (tagged is_sample=true)"),
    internship_mode: bool = Query(False, description="Internship & Fresher mode (Internship/Entry/Junior, eligible for candidate_origin, deadline within 30 days)"),
    limit: int = Query(50, ge=1, le=200, description="Results per page (1-200)"),
    offset: int = Query(0, ge=0, le=10000, description="Pagination offset")
):
    """
    Comprehensive global multi-criteria search.
    Intelligently scores and evaluates candidate eligibility across live indexed sources.
    Excludes synthesized sample listings unless ?demo=true is explicitly passed.
    """
    cat_id = category_id if isinstance(category_id, int) else None
    limit_val = max(1, min(limit if isinstance(limit, int) else 50, 200))
    offset_val = max(0, offset if isinstance(offset, int) else 0)
    q_val = q if isinstance(q, str) else None
    country_val = country if isinstance(country, str) else None
    workplace_val = workplace_type if isinstance(workplace_type, str) else None
    remote_policy_val = remote_policy if isinstance(remote_policy, str) else None
    exp_lvl_val = experience_level if isinstance(experience_level, str) else None
    emp_type_val = employment_type if isinstance(employment_type, str) else None
    visa_val = visa_sponsorship if isinstance(visa_sponsorship, bool) else None
    cand_origin_val = candidate_origin if isinstance(candidate_origin, str) else "Bangladesh"
    sort_by_val = sort_by if isinstance(sort_by, str) else "recent"
    source_val = source if isinstance(source, str) else None
    min_sal_val = min_salary if isinstance(min_salary, (int, float)) else None
    max_sal_val = max_salary if isinstance(max_salary, (int, float)) else None
    sal_curr_val = salary_currency if isinstance(salary_currency, str) else "BDT"
    sal_per_val = salary_period if isinstance(salary_period, str) else "Monthly"
    exp_years_val = experience if isinstance(experience, (int, float)) else 3.0
    include_sample = bool(demo) or os.environ.get("ENABLE_DEMO_DATA") == "1"
    owner_id = _resolve_owner_id(request)

    live_refresh_status = "not_needed"

    # Ensure category jobs are populated in DB before querying
    if cat_id:
        if cat_id not in bdjobs_client.category_map:
            raise HTTPException(status_code=404, detail=f"Unknown category_id: {cat_id}")
        init_db()
        conn = get_connection()
        cat_count = conn.cursor().execute(
            "SELECT count(*) FROM jobs WHERE category_id = ? AND COALESCE(is_sample, 0) = 0",
            (cat_id,)
        ).fetchone()[0]
        conn.close()
        if cat_count < 5 or refresh_live:
            try:
                live_cat_jobs = bdjobs_client.fetch_jobs_by_category(cat_id, page=1, rpp=50)
                if live_cat_jobs:
                    upsert_jobs(live_cat_jobs)
                    live_refresh_status = "ok"
            except Exception as e:
                logger.warning(f"[SearchAPI] Error fetching live category {cat_id}: {e}")
                live_refresh_status = "failed"

    results, diagnostics = search_global_jobs_with_diagnostics(
        q=q_val,
        category_id=cat_id,
        country=country_val,
        workplace_type=workplace_val,
        remote_policy=remote_policy_val,
        experience_level=exp_lvl_val,
        employment_type=emp_type_val,
        visa_sponsorship=visa_val,
        candidate_origin=cand_origin_val,
        sort_by=sort_by_val,
        source=source_val,
        freshness_days=freshness_days,
        min_salary=min_sal_val,
        max_salary=max_sal_val,
        salary_currency=sal_curr_val,
        salary_period=sal_per_val,
        limit=limit_val,
        offset=offset_val,
        include_sample=include_sample,
        owner_id=owner_id,
        internship_mode=bool(internship_mode)
    )

    # If query returned 0 results (or live refresh forced), run TTL-cached live fetch
    if q_val and (len(results) == 0 or refresh_live):
        allow_auto = (
            refresh_live
            or os.environ.get("JOB_ANALYZER_TESTING") != "1"
            or os.environ.get("JOB_ANALYZER_ALLOW_AUTO_REFRESH") == "1"
        )
        cache_key = f"{q_val.strip().lower()}|{(country_val or '').strip().lower()}|{cat_id or ''}"
        now_ts = time.time()
        with _REFRESH_LOCK:
            last_ts = _REFRESH_CACHE.get(cache_key, 0.0)
            is_fresh_cache = (not refresh_live) and ((now_ts - last_ts) < _REFRESH_TTL_SECONDS)
            if not is_fresh_cache and allow_auto:
                _REFRESH_CACHE[cache_key] = now_ts

        if is_fresh_cache and len(results) == 0:
            live_refresh_status = "cached_empty"
        elif not allow_auto and len(results) == 0:
            live_refresh_status = "skipped_in_test"
        elif allow_auto:
            try:
                live_jobs = global_aggregator.fetch_all(
                    query=q_val,
                    country=country_val,
                    include_sample=include_sample,
                    limit_per_source=25
                )
                if live_jobs:
                    upsert_jobs([j for j in live_jobs if not j.is_sample])
                    results, diagnostics = search_global_jobs_with_diagnostics(
                        q=q_val,
                        category_id=cat_id,
                        country=country_val,
                        workplace_type=workplace_val,
                        remote_policy=remote_policy_val,
                        experience_level=exp_lvl_val,
                        employment_type=emp_type_val,
                        visa_sponsorship=visa_val,
                        candidate_origin=cand_origin_val,
                        sort_by=sort_by_val,
                        source=source_val,
                        freshness_days=freshness_days,
                        min_salary=min_sal_val,
                        max_salary=max_sal_val,
                        salary_currency=sal_curr_val,
                        salary_period=sal_per_val,
                        limit=limit_val,
                        offset=offset_val,
                        include_sample=include_sample,
                        owner_id=owner_id,
                        internship_mode=bool(internship_mode)
                    )
                    live_refresh_status = "ok" if results else "triggered_0_found"
                else:
                    live_refresh_status = "triggered_0_found"
            except Exception as e:
                logger.warning(f"[SearchAPI] Live refresh failed for q='{q_val}': {e}")
                live_refresh_status = "failed"

    demo_added = 0
    if include_sample and offset_val == 0 and not internship_mode:
        existing_ids = {r.id for r in results}
        demo_jobs = _build_demo_sample_jobs(q_val, country_val, cat_id, workplace_val, limit_val)
        for dj in demo_jobs:
            if dj.id not in existing_ids:
                results.append(dj)
                existing_ids.add(dj.id)
                demo_added += 1

    if internship_mode:
        results = [r for r in results if r.candidate_eligibility and r.candidate_eligibility.is_eligible]

    # Tally evaluated sources across matching pool
    sources_evaluated: Dict[str, int] = {}
    for r in results:
        src = r.source or "Unknown"
        sources_evaluated[src] = sources_evaluated.get(src, 0) + 1

    # Score and rank against candidate profile
    skills_list = [s.strip() for s in skills.split(",") if s.strip()] if isinstance(skills, str) and skills else []
    profile = UserProfile(
        candidate_origin_country=cand_origin_val,
        target_category_ids=[cat_id] if cat_id else [],
        skills=skills_list,
        experience_years=exp_years_val,
        preferred_countries=[country_val] if country_val and country_val != "Worldwide" else [],
        preferred_workplace_type=[workplace_val] if workplace_val else ["Remote", "Hybrid", "On-site"]
    )

    ranked = scorer.rank_jobs(results, profile)
    if internship_mode:
        ranked.sort(key=lambda x: (
            1 if x.job.experience_level == "Internship" else 0,
            x.job.deadline.isoformat() if x.job.deadline else "9999-12-31",
            -x.score.final_score
        ), reverse=False)
        # Put Internship first while keeping earliest deadline and highest score
        ranked.sort(key=lambda x: (
            1 if x.job.experience_level == "Internship" else 0,
            x.score.final_score
        ), reverse=True)

    reconciled_health, reconciled_unavail = _reconcile_source_health()
    base_total = len(ranked) if internship_mode else diagnostics.get("total_matches", len(ranked))
    if demo_added:
        base_total += demo_added

    return {
        "total": len(ranked),
        "total_matches": base_total,
        "limit": limit_val,
        "offset": offset_val,
        "demo": include_sample,
        "internship_mode": bool(internship_mode),
        "live_refresh": live_refresh_status,
        "query": q_val,
        "category_id": cat_id,
        "country": country_val or "All Countries",
        "candidate_origin": cand_origin_val,
        "sources_evaluated": sources_evaluated,
        "source_health": reconciled_health,
        "unavailable_sources": reconciled_unavail,
        "search_diagnostics": diagnostics,
        "results": _slim_scored_dicts(ranked)
    }

VALID_REMOTE_REGIONS = {
    "All", "Worldwide", "Bangladesh Eligible",
    "Asia-Pacific", "Europe", "North America", "Middle East", "Oceania", "Americas"
}

@app.get("/api/global/remote")
def get_remote_jobs(
    region: Optional[str] = Query("Worldwide", description="Worldwide, Bangladesh Eligible, Asia-Pacific, Europe, North America, All"),
    candidate_origin: str = Query("Bangladesh", max_length=100, description="Applicant home country"),
    q: Optional[str] = Query(None, max_length=200, description="Keywords"),
    demo: bool = Query(False),
    limit: int = Query(50, ge=1, le=200)
):
    """Dedicated Remote-First endpoint delivering international and regional remote opportunities."""
    if region and region not in VALID_REMOTE_REGIONS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown region '{region}'. Valid regions: {', '.join(sorted(VALID_REMOTE_REGIONS))}"
        )

    all_remote = search_global_jobs(
        q=q,
        workplace_type="Remote",
        candidate_origin=candidate_origin,
        include_sample=bool(demo),
        limit=200
    )

    if region and region != "All":
        if region == "Worldwide":
            all_remote = [j for j in all_remote if j.remote_eligibility.policy == "Worldwide"]
        elif region == "Bangladesh Eligible":
            all_remote = [j for j in all_remote if j.candidate_eligibility.is_eligible]
        else:
            all_remote = [j for j in all_remote if region in j.remote_eligibility.allowed_regions or j.remote_eligibility.policy == "Worldwide"]

    profile = UserProfile(
        candidate_origin_country=candidate_origin,
        preferred_workplace_type=["Remote"]
    )
    ranked = scorer.rank_jobs(all_remote[:limit], profile)
    return {
        "total": len(ranked),
        "region_filter": region,
        "candidate_origin": candidate_origin,
        "results": _slim_scored_dicts(ranked)
    }

@app.get("/api/global/countries")
def get_country_explorer(demo: bool = Query(False)):
    """Country Explorer directory aggregating metrics for major worldwide job markets."""
    stats = get_country_explorer_stats(include_sample=bool(demo))
    return {"countries": stats}

@app.get("/api/global/recommendations")
def get_recommendations(
    skills: str = Query("Python, React", max_length=400, description="Candidate skills"),
    experience: float = Query(2.0, ge=0.0, le=60.0, description="Years of experience"),
    education: str = Query("CSE Student", max_length=200, description="Education level"),
    candidate_origin: str = Query("Bangladesh", max_length=100, description="Candidate home country"),
    remote_preferred: bool = Query(True)
):
    """Personalized job recommendations evaluating eligible jobs across the live catalog."""
    skills_list = [s.strip() for s in skills.split(",") if s.strip()]

    # Query skill-targeted matches first so requested skills aren't missed by top-200 slice
    is_student_or_fresher = experience <= 1.0 or any(k in education.lower() for k in ["student", "fresh", "beginner", "intern"])
    pool_jobs: List[NormalizedJob] = []
    seen_ids = set()

    for sk in skills_list[:5]:
        for sj in search_global_jobs(q=sk, candidate_origin=candidate_origin, limit=80):
            if sj.id not in seen_ids:
                pool_jobs.append(sj)
                seen_ids.add(sj.id)

    for pj in search_global_jobs(candidate_origin=candidate_origin, limit=200):
        if pj.id not in seen_ids:
            pool_jobs.append(pj)
            seen_ids.add(pj.id)

    if is_student_or_fresher:
        entry_jobs = search_global_jobs(candidate_origin=candidate_origin, experience_level="Entry Level", limit=100)
        intern_jobs = search_global_jobs(candidate_origin=candidate_origin, experience_level="Internship", limit=100)
        for ej in entry_jobs + intern_jobs:
            if ej.id not in seen_ids:
                pool_jobs.append(ej)
                seen_ids.add(ej.id)

    profile = UserProfile(
        candidate_origin_country=candidate_origin,
        skills=skills_list,
        experience_years=experience,
        education_level=education,
        preferred_workplace_type=["Remote", "Hybrid", "On-site"] if not remote_preferred else ["Remote"]
    )

    ranked = scorer.rank_jobs(pool_jobs, profile)

    def _skill_hit_count(job_obj: NormalizedJob) -> int:
        if not skills_list:
            return 0
        hay = f"{job_obj.title} {' '.join(job_obj.skills_required or [])} {job_obj.job_context}".lower()
        hits = 0
        for sk in skills_list:
            sk_l = sk.lower()
            pat = r"(?<![a-z0-9_+#])" + re.escape(sk_l) + r"(?![a-z0-9_+#])"
            if re.search(pat, hay):
                hits += 1
        return hits

    ranked.sort(key=lambda x: (
        _skill_hit_count(x.job),
        1 if (is_student_or_fresher and x.job.experience_level in ["Internship", "Entry Level", "Junior"]) else 0,
        1 if x.job.candidate_eligibility.is_eligible else 0,
        x.score.final_score
    ), reverse=True)

    return {
        "candidate_profile": {
            "origin": candidate_origin,
            "skills": skills_list,
            "experience": experience,
            "education": education
        },
        "total_evaluated": len(pool_jobs),
        "total_recommendations": len(ranked),
        "results": _slim_scored_dicts(ranked[:25])
    }

@app.get("/api/global/tracker")
def list_global_tracked_jobs(request: Request):
    """Retrieve all jobs across the 8 application pipeline stages for this user."""
    owner_id = _resolve_owner_id(request)
    return {"owner_id": owner_id, "tracked_jobs": get_tracked_jobs(owner_id=owner_id)}

@app.get("/api/global/tracker/history")
def get_global_tracker_history(request: Request, job_id: Optional[str] = None):
    owner_id = _resolve_owner_id(request)
    return {"owner_id": owner_id, "history": get_tracker_history(job_id=job_id, owner_id=owner_id)}

@app.post("/api/global/tracker")
def update_global_tracked_job(request: Request, payload: TrackJobRequest):
    """Update pipeline stage, notes, dates, and recruiter contact for a job."""
    _check_rate_limit(request, "tracker_write", max_requests=60, window_seconds=60)
    owner_id = _resolve_owner_id(request)
    if payload.status not in VALID_TRACKER_STAGES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid tracker status '{payload.status}'. Must be one of: {', '.join(VALID_TRACKER_STAGES)}"
        )
    try:
        set_job_status(
            job_id=payload.job_id,
            status=payload.status,
            notes=payload.notes,
            score=payload.score,
            application_date=payload.application_date,
            interview_date=payload.interview_date,
            recruiter_info=payload.recruiter_info,
            followup_date=payload.followup_date,
            owner_id=owner_id,
            require_existing_job=True
        )
    except ValueError as e:
        msg = str(e)
        code = 404 if "does not exist" in msg else 422
        raise HTTPException(status_code=code, detail=msg)
    return {"status": "success", "owner_id": owner_id, "job_id": payload.job_id, "new_status": payload.status}

@app.delete("/api/global/tracker/{job_id}")
def remove_global_tracked_job(request: Request, job_id: str):
    _check_rate_limit(request, "tracker_write", max_requests=60, window_seconds=60)
    owner_id = _resolve_owner_id(request)
    deleted = delete_tracked_job(job_id=job_id, owner_id=owner_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Tracked job not found")
    return {"status": "success", "deleted": job_id}

@app.get("/api/global/alerts")
def get_global_alerts(request: Request):
    """Retrieve per-user alert subscriptions and separate matched jobs."""
    owner_id = _resolve_owner_id(request)
    subs = list_alert_subscriptions(owner_id=owner_id)
    matches = list_alert_matches(owner_id=owner_id)
    return {"owner_id": owner_id, "alerts": subs, "subscriptions": subs, "matches": matches}

@app.post("/api/global/alerts")
def create_global_alert(request: Request, payload: CreateAlertRequest):
    """Save a new user-defined job alert subscription in SQLite."""
    _check_rate_limit(request, "alerts_write", max_requests=30, window_seconds=60)
    owner_id = _resolve_owner_id(request)
    target = (payload.notify_target or "").strip()
    if payload.notify_channel == "email" and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", target):
        raise HTTPException(status_code=422, detail="Valid email address required for email notifications.")
    if payload.notify_channel == "telegram" and not re.match(r"^-?\d{5,20}$", target):
        raise HTTPException(status_code=422, detail="Valid numeric Telegram chat ID required for Telegram notifications.")

    sub = create_alert_subscription(
        title=payload.title,
        query=payload.query,
        country=payload.country,
        remote_only=payload.remote_only,
        international_only=payload.international_only,
        experience_level=payload.experience_level,
        notify_channel=payload.notify_channel,
        notify_target=target,
        owner_id=owner_id
    )
    return {"status": "success", "alert": sub}

@app.post("/api/global/alerts/evaluate")
def evaluate_global_alerts(request: Request, send_notifications: bool = Query(True)):
    """Evaluate active subscriptions for this user, record new matches, and send configured digests."""
    _check_rate_limit(request, "alerts_eval", max_requests=15, window_seconds=60)
    owner_id = _resolve_owner_id(request)
    base_url = str(request.base_url).rstrip("/")
    summary = evaluate_and_notify(owner_id=owner_id, send_notifications=send_notifications, base_url=base_url)
    return {"status": "success", "owner_id": owner_id, **summary}

@app.get("/api/global/alerts/digest")
def get_global_alert_digest(request: Request, mark_read: bool = Query(False)):
    """Retrieve matched alert digest items for the user."""
    owner_id = _resolve_owner_id(request)
    matches = list_alert_matches(owner_id=owner_id, limit=50)
    unread_count = len([m for m in matches if not m.get("is_read")])
    if mark_read and unread_count:
        mark_alert_matches_read(owner_id=owner_id)
    return {"owner_id": owner_id, "unread_count": unread_count, "matches": matches}

@app.get("/api/global/alerts/unsubscribe/{token}")
def unsubscribe_global_alert(token: str):
    """Pause/unsubscribe an alert subscription using its unique token."""
    updated = unsubscribe_by_token(token)
    if not updated:
        raise HTTPException(status_code=404, detail="Unsubscribe token not found")
    return {"status": "unsubscribed", "subscription_id": updated["id"], "title": updated["title"], "is_active": updated["is_active"]}

@app.get("/api/jobs/{job_id}/detail")
def get_job_detail_with_trust_panel(
    job_id: str,
    candidate_origin: str = Query("Bangladesh", max_length=100),
    candidate_timezone: str = Query("Asia/Dhaka", max_length=100),
    skills: str = Query("", max_length=400),
    experience: float = Query(3.0, ge=0.0, le=60.0)
):
    """
    Job Detail Drawer + Trust Panel endpoint.
    Returns full job description, eligibility + remote policy evidence, monthly + annual BDT/USD salary,
    timezone overlap evaluation for Dhaka/candidate zone, score breakdown, source provenance, and ATS flow.
    """
    conn = get_connection()
    row = conn.cursor().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")

    job = row_to_normalized_job(row, candidate_origin)
    skills_list = [s.strip() for s in skills.split(",") if s.strip()] if skills else []
    profile = UserProfile(
        candidate_origin_country=candidate_origin,
        skills=skills_list,
        experience_years=experience,
        preferred_workplace_type=[job.workplace_type]
    )
    scored = scorer.score_job(job, profile)

    country_to_tz = {
        "United States": "America/New_York",
        "Germany": "Europe/Berlin",
        "United Kingdom": "Europe/London",
        "India": "Asia/Kolkata",
        "Singapore": "Asia/Singapore",
        "Japan": "Asia/Tokyo",
        "Australia": "Australia/Sydney",
        "Canada": "America/Toronto",
        "United Arab Emirates": "Asia/Dubai",
        "Bangladesh": "Asia/Dhaka"
    }
    emp_tz = country_to_tz.get(job.country, "America/New_York")
    try:
        tz_eval = feasibility_engine.evaluate(
            candidate_timezone=candidate_timezone,
            flexibility_tier=FlexibilityTier.MODERATE_EVENING,
            employer_timezone=emp_tz,
            required_overlap_hours=4.0,
            job_description_text=f"{job.title} {job.job_context}"
        )
    except ValueError:
        tz_eval = feasibility_engine.evaluate(
            candidate_timezone="Asia/Dhaka",
            flexibility_tier=FlexibilityTier.MODERATE_EVENING,
            employer_timezone=emp_tz,
            required_overlap_hours=4.0
        )

    app_flow = None
    try:
        app_flow = apply_resolver.resolve_application(
            job_id=job.id,
            apply_url=job.apply_url,
            job_title=job.title,
            company_name=job.company.name,
            location=job.location or job.country,
            skills=job.skills_required,
            job_source=job.source
        ).model_dump()
    except ValueError:
        app_flow = None

    ann_bdt_min = job.salary.salary_bdt_min
    ann_bdt_max = job.salary.salary_bdt_max or ann_bdt_min
    ann_usd_min = job.salary.salary_usd_min
    ann_usd_max = job.salary.salary_usd_max or ann_usd_min

    last_verified = (
        (job.collected_at.isoformat() if job.collected_at else None)
        or (job.updated_at.isoformat() if job.updated_at else None)
        or (job.publish_date.isoformat() if job.publish_date else None)
    )

    skill_gap = analyze_job_skill_gap(
        user_skills=skills_list,
        job_skills=job.skills_required,
        job_context=job.job_context,
        job_title=job.title
    )

    return {
        "job": job.model_dump(),
        "score": scored.score.model_dump(),
        "skill_gap": skill_gap,
        "trust_panel": {
            "source": job.source,
            "source_reliability": job.source_reliability,
            "is_sample": job.is_sample,
            "last_verified_at": last_verified,
            "deadline": job.deadline.isoformat() if job.deadline else None,
            "eligibility": {
                "is_eligible": job.candidate_eligibility.is_eligible,
                "status": job.candidate_eligibility.status,
                "reason": job.candidate_eligibility.reason,
                "remote_policy": job.remote_eligibility.policy,
                "remote_evidence": job.remote_eligibility.remote_evidence,
                "visa_sponsorship": job.remote_eligibility.visa_sponsorship,
            },
            "salary_canonical": {
                "disclosed": job.salary.disclosed,
                "raw_text": job.salary.raw_text,
                "currency": job.salary.currency,
                "period": job.salary.period,
                "monthly_bdt_min": round(ann_bdt_min / 12.0) if ann_bdt_min else None,
                "monthly_bdt_max": round(ann_bdt_max / 12.0) if ann_bdt_max else None,
                "annual_bdt_min": round(ann_bdt_min) if ann_bdt_min else None,
                "annual_bdt_max": round(ann_bdt_max) if ann_bdt_max else None,
                "monthly_usd_min": round(ann_usd_min / 12.0) if ann_usd_min else None,
                "monthly_usd_max": round(ann_usd_max / 12.0) if ann_usd_max else None,
                "annual_usd_min": round(ann_usd_min) if ann_usd_min else None,
                "annual_usd_max": round(ann_usd_max) if ann_usd_max else None,
            },
            "timezone_feasibility": tz_eval,
        },
        "application_flow": app_flow
    }

@app.patch("/api/global/alerts/{sub_id}")
def patch_global_alert(request: Request, sub_id: int, payload: UpdateAlertRequest):
    _check_rate_limit(request, "alerts_write", max_requests=30, window_seconds=60)
    owner_id = _resolve_owner_id(request)
    updated = update_alert_subscription(sub_id=sub_id, is_active=payload.is_active, title=payload.title, owner_id=owner_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Alert subscription not found")
    return {"status": "success", "alert": updated}

@app.delete("/api/global/alerts/{sub_id}")
def remove_global_alert(request: Request, sub_id: int):
    _check_rate_limit(request, "alerts_write", max_requests=30, window_seconds=60)
    owner_id = _resolve_owner_id(request)
    if not delete_alert_subscription(sub_id=sub_id, owner_id=owner_id):
        raise HTTPException(status_code=404, detail="Alert subscription not found")
    return {"status": "success", "deleted_id": sub_id}

@app.get("/api/global/currencies")
def get_currencies():
    """Exchange rates and conversion table relative to USD and BDT."""
    return {
        "base_currency": "USD",
        "rates": EXCHANGE_RATES_TO_USD,
        "bdt_per_usd": 120.0,
        "metadata": EXCHANGE_RATE_METADATA
    }

# ==================== LEGACY & CORE ENDPOINTS ====================

@app.get("/api/job-roles")
def get_job_roles(q: Optional[str] = Query(None, max_length=100)):
    """Return structured job roles and skills for intelligent autocomplete."""
    if os.path.exists(JOB_ROLES_PATH):
        with open(JOB_ROLES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if q:
                query = q.strip().lower()
                data = [item for item in data if query in item['title'].lower() or query in item.get('category', '').lower()]
            return {"roles": data}
    return {"roles": []}

@app.get("/api/taxonomy")
def get_taxonomy():
    """Return all 64 verified categories and industries."""
    if os.path.exists(TAXONOMY_PATH):
        with open(TAXONOMY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"categories": [], "industries": []}

@app.get("/api/jobs")
def get_ranked_jobs(
    category_id: int = Query(8, description="BDJobs Category ID"),
    skills: str = Query("", max_length=400, description="Comma-separated skills"),
    experience: float = Query(3.0, ge=0.0, le=60.0, description="Years of experience"),
    w_recency: float = Query(0.20, ge=0.0, le=1.0, description="Weight for recency (0-1)"),
    w_salary: float = Query(0.30, ge=0.0, le=1.0, description="Weight for salary (0-1)"),
    w_profile: float = Query(0.35, ge=0.0, le=1.0, description="Weight for profile match (0-1)"),
    w_employer: float = Query(0.15, ge=0.0, le=1.0, description="Weight for employer credibility (0-1)"),
    include_partners: bool = Query(False, description="Include sample partner demo listings (deprecated/off by default)")
):
    """Fetch, normalize, score, and rank jobs for a validated category."""
    if category_id not in bdjobs_client.category_map:
        raise HTTPException(status_code=404, detail=f"Category ID {category_id} not found in taxonomy.")

    total_w = w_recency + w_salary + w_profile + w_employer
    if total_w <= 0:
        raise HTTPException(status_code=422, detail="At least one scoring weight must be greater than 0.")
    # Normalize weights to sum to 1.0
    norm_weights = ScoringWeights(
        w_recency=w_recency / total_w,
        w_salary=w_salary / total_w,
        w_profile=w_profile / total_w,
        w_employer=w_employer / total_w
    )

    cat_info = bdjobs_client.get_category_info(category_id)
    skills_list = [s.strip() for s in skills.split(",") if s.strip()]

    profile = UserProfile(
        target_category_ids=[category_id],
        skills=skills_list,
        experience_years=experience
    )

    custom_scorer = JobScorer(norm_weights)

    jobs = bdjobs_client.fetch_jobs_by_category(category_id, page=1, rpp=50)
    data_freshness = "live" if jobs else "cached_fallback"

    if include_partners:
        partner_jobs = fetch_sample_partner_jobs(category_id, cat_info['name'])
        jobs.extend(partner_jobs)

    if jobs:
        upsert_jobs([j for j in jobs if not j.is_sample])
    else:
        # Fallback to local cached DB jobs for this category, explicitly tagged cached_fallback
        jobs = search_global_jobs(category_id=category_id, limit=50)

    ranked = custom_scorer.rank_jobs(jobs, profile)

    return {
        "category": cat_info,
        "data_freshness": data_freshness,
        "weights_applied": norm_weights.model_dump(),
        "total_evaluated": len(ranked),
        "results": _slim_scored_dicts(ranked)
    }

@app.post("/api/ingest/linkedin")
def ingest_linkedin_job(request: Request, payload: LinkedInIngestRequest):
    """ToS-Compliant structured paste parser for LinkedIn listings (private to submitter)."""
    _check_rate_limit(request, "paste_ingest", max_requests=20, window_seconds=60)
    cat_info = bdjobs_client.get_category_info(payload.target_category_id)
    job = parse_pasted_linkedin_text(payload.text, payload.target_category_id, cat_info['name'])

    if not job:
        raise HTTPException(status_code=400, detail="Could not parse job from pasted text.")

    try:
        apply_resolver.validate_apply_url(job.apply_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    owner_id = _resolve_owner_id(request)
    job.owner_id = owner_id
    job.is_user_submitted = True

    profile = UserProfile(
        target_category_ids=[payload.target_category_id],
        skills=payload.user_skills,
        experience_years=payload.user_experience
    )

    upsert_jobs([job])
    scored = scorer.score_job(job, profile)
    return scored.model_dump()

@app.post("/api/ingest/facebook")
def ingest_facebook_job(request: Request, payload: FacebookIngestRequest):
    """
    ToS-Compliant manual-paste or Graph API ingestion for Facebook job posts (private to submitter).
    """
    _check_rate_limit(request, "paste_ingest", max_requests=20, window_seconds=60)
    cat_info = bdjobs_client.get_category_info(payload.target_category_id)
    job = parse_pasted_facebook_text(payload.text, payload.target_category_id, cat_info['name'])

    if not job:
        raise HTTPException(status_code=400, detail="Could not parse job from pasted Facebook text.")

    try:
        apply_resolver.validate_apply_url(job.apply_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    owner_id = _resolve_owner_id(request)
    job.owner_id = owner_id
    job.is_user_submitted = True

    profile = UserProfile(
        target_category_ids=[payload.target_category_id],
        skills=payload.user_skills,
        experience_years=payload.user_experience
    )

    upsert_jobs([job])
    scored = scorer.score_job(job, profile)
    return scored.model_dump()


@app.post("/api/apply/resolve", response_model=ApplicationResolution)
def resolve_job_application(payload: ResolveApplyRequest):
    """
    Intelligently analyzes and resolves job application URLs for international platforms.
    Validates URL scheme/host strictly and rejects unsafe URLs (javascript:, data:, relative paths).
    """
    target_url = payload.apply_url
    title = payload.title
    company = payload.company
    location = payload.location
    skills = payload.skills
    source = payload.source

    if payload.job_id:
        existing = get_job_by_id(payload.job_id)
        if existing:
            target_url = target_url or existing.apply_url
            title = title or existing.title
            company = company or existing.company.name
            location = location or (existing.location or existing.country)
            skills = skills or existing.skills_required
            source = source or existing.source

    if not target_url:
        raise HTTPException(status_code=400, detail="Apply URL or valid job_id required")

    try:
        return apply_resolver.resolve_application(
            job_id=payload.job_id,
            apply_url=target_url,
            job_title=title or "",
            company_name=company or "",
            location=location or "",
            skills=skills or [],
            job_source=source or "Global"
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/apply/job/{job_id}", response_model=ApplicationResolution)
def get_job_application_flow(job_id: str):
    """Returns the resolved application flow for any job ID in the system."""
    job = get_job_by_id(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found in catalog")

    try:
        return apply_resolver.resolve_application(
            job_id=job.id,
            apply_url=job.apply_url,
            job_title=job.title,
            company_name=job.company.name,
            location=job.location or job.country,
            skills=job.skills_required,
            job_source=job.source
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/profile/resume")
def import_resume_profile(request: Request, payload: ResumeImportRequest):
    """2.4 Extract skills, experience, education, and empirical market skill gap from CV text."""
    _check_rate_limit(request, "resume_parse", max_requests=30, window_seconds=60)
    try:
        return parse_resume_text(payload.text)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

@app.get("/api/analytics")
def get_analytics(category_id: Optional[int] = None, demo: bool = Query(False)):
    return get_market_analytics(category_id, include_sample=bool(demo))

@app.get("/api/analytics/bangladesh")
def get_bangladesh_analytics():
    """2.7 Bangladesh-specific market analytics comparing local vs worldwide remote-eligible jobs."""
    return get_bangladesh_market_analytics()

@app.get("/api/tracker")
def list_tracked_jobs(request: Request):
    owner_id = _resolve_owner_id(request)
    return {"owner_id": owner_id, "tracked_jobs": get_tracked_jobs(owner_id=owner_id)}

@app.post("/api/tracker")
def update_tracked_job(request: Request, payload: TrackJobRequest):
    return update_global_tracked_job(request, payload)

@app.get("/api/alerts")
def get_alerts(request: Request):
    return get_global_alerts(request)

def _extract_max_salary_usd(salary_str: str) -> float:
    from core.normalizer import parse_salary
    info = parse_salary(salary_str, "USD")
    if not info.disclosed:
        return 0.0
    return float(info.salary_usd_max or info.salary_usd_min or 0.0)

@app.get("/api/companies")
def list_companies(
    q: Optional[str] = Query(None, max_length=100),
    industry: Optional[str] = Query(None, max_length=100),
    remote_only: bool = False,
    sort_by: str = "name"
):
    """
    Returns curated company directory with industry, typical roles, remote policy, and parsed numeric salary sorting.
    """
    if not os.path.exists(COMPANIES_PATH):
        return {"total": 0, "companies": []}

    try:
        with open(COMPANIES_PATH, "r", encoding="utf-8") as f:
            comps = json.load(f)
    except Exception:
        return {"total": 0, "companies": []}

    filtered = []
    for c in comps:
        if q:
            q_low = q.lower().strip()
            c_name = c.get("name", "").lower()
            c_ind = c.get("industry", "").lower()
            roles = " ".join(c.get("typical_roles", [])).lower()
            if q_low not in c_name and q_low not in c_ind and q_low not in roles:
                continue

        if industry and industry.lower() not in c.get("industry", "").lower():
            continue

        if remote_only and c.get("workplace_type") != "Remote":
            continue

        filtered.append(c)

    # When searching by query, also include distinct live employers from DB if not already in curated list
    if q and q.strip():
        seen_names = {c.get("name", "").lower() for c in filtered}
        try:
            conn = get_connection()
            live_rows = conn.cursor().execute(
                """
                SELECT company_name,
                       MAX(location) AS sample_location,
                       MAX(workplace_type) AS sample_workplace,
                       MAX(remote_policy) AS sample_policy,
                       MAX(category_name) AS sample_industry,
                       COUNT(*) AS open_count
                FROM jobs
                WHERE COALESCE(is_sample, 0) = 0
                  AND LOWER(company_name) LIKE ?
                GROUP BY LOWER(company_name)
                ORDER BY open_count DESC
                LIMIT 25
                """,
                (f"%{q.strip().lower()}%",)
            ).fetchall()
            conn.close()
            for r in live_rows:
                cname = (r["company_name"] or "").strip()
                if not cname or cname.lower() in seen_names:
                    continue
                if industry and industry.lower() not in (r["sample_industry"] or "").lower():
                    continue
                if remote_only and r["sample_workplace"] != "Remote":
                    continue
                filtered.append({
                    "name": cname,
                    "industry": r["sample_industry"] or "Technology",
                    "location": r["sample_location"] or "Global",
                    "workplace_type": r["sample_workplace"] or "Hybrid",
                    "remote_policy": r["sample_policy"] or "Regional",
                    "salary_range": "Market Competitive",
                    "typical_roles": [],
                    "live_openings_count": r["open_count"],
                    "source": "live_catalog",
                })
                seen_names.add(cname.lower())
        except Exception:
            pass

    if sort_by == "salary_desc":
        filtered.sort(key=lambda x: _extract_max_salary_usd(x.get("salary_range", "")), reverse=True)
    elif sort_by == "name":
        filtered.sort(key=lambda x: x.get("name", "").lower())

    return {
        "total": len(filtered),
        "companies": filtered
    }

@app.get("/api/companies/{company_name}")
def get_company_detail(company_name: str):
    """2.9 Company profile page with real live openings from SQLite (no sample postings)."""
    comps = []
    if os.path.exists(COMPANIES_PATH):
        try:
            with open(COMPANIES_PATH, "r", encoding="utf-8") as f:
                comps = json.load(f)
        except Exception:
            comps = []

    target = company_name.strip().lower()
    matched = next(
        (c for c in comps if c.get("name", "").lower() == target or c.get("name", "").lower().replace(" ", "-") == target),
        None
    )

    lookup_name = matched["name"] if matched else company_name.strip()
    live_jobs = get_company_live_openings(lookup_name, limit=25)
    if not matched and not live_jobs:
        raise HTTPException(status_code=404, detail=f"Company '{company_name}' not found")

    if not matched:
        first = live_jobs[0]
        matched = {
            "name": first.company.name,
            "industry": first.category_name or "Technology",
            "location": first.location or first.country,
            "workplace_type": first.workplace_type,
            "remote_policy": first.remote_eligibility.policy,
            "salary_range": "See live openings",
            "typical_roles": sorted({j.title for j in live_jobs})[:5],
            "source": "live_catalog",
        }

    return {
        "company": matched,
        "live_openings_count": len(live_jobs),
        "live_openings": [j.model_dump() for j in live_jobs],
        "last_checked_at": max((j.collected_at.isoformat() for j in live_jobs if j.collected_at), default=None)
    }


# Serve static files and analytical figures
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

if os.path.exists(FIGURES_DIR):
    app.mount("/reports/figures", StaticFiles(directory=FIGURES_DIR), name="figures")

# Direct root asset endpoints for cross-platform hosting parity
@app.get("/styles.css")
def serve_root_styles():
    css_path = os.path.join(STATIC_DIR, "styles.css")
    if os.path.exists(css_path):
        return FileResponse(
            css_path,
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400"}
        )
    raise HTTPException(status_code=404, detail="styles.css not found")

@app.get("/app.js")
def serve_root_app():
    js_path = os.path.join(STATIC_DIR, "app.js")
    if os.path.exists(js_path):
        return FileResponse(
            js_path,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400"}
        )
    raise HTTPException(status_code=404, detail="app.js not found")

@app.get("/autocomplete.js")
def serve_root_autocomplete():
    js_path = os.path.join(STATIC_DIR, "autocomplete.js")
    if os.path.exists(js_path):
        return FileResponse(
            js_path,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400"}
        )
    raise HTTPException(status_code=404, detail="autocomplete.js not found")

@app.get("/bookmarklet.js")
def serve_root_bookmarklet():
    js_path = os.path.join(STATIC_DIR, "bookmarklet.js")
    if os.path.exists(js_path):
        return FileResponse(
            js_path,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "public, max-age=86400"}
        )
    raise HTTPException(status_code=404, detail="bookmarklet.js not found")


@app.get("/robots.txt", response_class=PlainTextResponse)
def serve_robots_txt():
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /docs\n"
        "Disallow: /redoc\n"
        "Disallow: /openapi.json\n"
    )

@app.get("/api/analytics/ai-market")
def get_ai_market_analytics():
    """
    Returns empirical AI/Data Science job market statistics:
    role distributions, skill rankings, salary benchmarks, remote work prevalence,
    co-occurrences, and answered research questions.
    """
    if os.path.exists(INSIGHTS_PATH):
        try:
            with open(INSIGHTS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            pass
    return {"status": "loading", "message": "Market insights computing or unavailable"}

@app.get("/api/analytics/download/{asset_type}")
def download_analytics_asset(asset_type: str):
    """
    Serves core project deliverables:
    - 'notebook': Jupyter Notebook (.ipynb)
    - 'sql': SQL queries suite (.sql)
    - 'powerbi': Power BI template (.pbix)
    - 'dax': Power BI DAX measures (.dax)
    - 'csv': Cleaned analytical dataset (.csv)
    - 'salaries_csv': Cleaned salary benchmarks (.csv)
    """
    asset_map = {
        "notebook": (os.path.join(NOTEBOOKS_DIR, "job_market_analysis.ipynb"), "job_market_analysis.ipynb", "application/x-ipynb+json"),
        "sql": (os.path.join(SQL_DIR, "job_market_queries.sql"), "job_market_queries.sql", "text/plain"),
        "powerbi": (os.path.join(POWERBI_DIR, "dashboard.pbix"), "dashboard.pbix", "application/octet-stream"),
        "dax": (os.path.join(POWERBI_DIR, "DAX_Measures.dax"), "DAX_Measures.dax", "text/plain"),
        "csv": (os.path.join(BASE_DIR, "data", "processed", "ai_job_postings_cleaned.csv"), "ai_job_postings_cleaned.csv", "text/csv"),
        "salaries_csv": (os.path.join(BASE_DIR, "data", "processed", "ai_salaries_cleaned.csv"), "ai_salaries_cleaned.csv", "text/csv")
    }
    if asset_type not in asset_map:
        raise HTTPException(status_code=404, detail="Asset type not found")
    
    file_path, filename, media_type = asset_map[asset_type]
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail=f"File {filename} not generated yet")
    
    return FileResponse(file_path, media_type=media_type, filename=filename)

@app.api_route("/", methods=["GET", "HEAD"])
def serve_dashboard():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(
            index_file,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache, must-revalidate"}
        )
    return JSONResponse({"status": "AI Job Market Analytics API active.", "version": APP_VERSION})

@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    try:
        conn = get_connection()
        db_jobs = conn.cursor().execute("SELECT COUNT(*) FROM jobs WHERE COALESCE(is_sample, 0) = 0").fetchone()[0]
        conn.close()
        active_sources = len(source_registry.get_active_sources())
        return {
            "status": "healthy",
            "version": APP_VERSION,
            "db_ok": True,
            "live_jobs_count": db_jobs,
            "active_sources": active_sources,
        }
    except Exception as e:
        return JSONResponse(status_code=503, content={"status": "unhealthy", "db_ok": False, "error": str(e)})


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    uvicorn.run("app:app", host=host, port=port, reload=False if os.environ.get("PORT") else True)

