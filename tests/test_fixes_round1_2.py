"""
Comprehensive regression tests covering Round 1 (Trust & Safety) and Round 2 (Correctness)
fixes from job-analyzer-features-fix-and-add-report.md.
"""

import os
import pytest
from fastapi.testclient import TestClient

from app import app
from core.db import upsert_jobs, get_market_analytics
from core.models import NormalizedJob, CompanyInfo, SalaryInfo, ExperienceRequirement
from core.normalizer import (
    parse_salary, parse_experience, classify_experience_level,
    classify_remote_policy, evaluate_candidate_eligibility
)
from ingestion.facebook_parser import parse_pasted_facebook_text
from scoring.scorer import JobScorer
from core.models import UserProfile

client = TestClient(app)


# ==================== 1.1 SEARCH CRASH, EMPLOYMENT_TYPE, PAGINATION, LIKE ESCAPING ====================

def test_search_live_refresh_rare_query_no_crash(monkeypatch):
    from ingestion import aggregator
    called = {"flag": False}

    def fake_fetch_all(**kwargs):
        called["flag"] = True
        return []

    monkeypatch.setattr(aggregator.global_aggregator, "fetch_all", fake_fetch_all)
    res = client.get("/api/global/search?q=QuantumCompilerZ99&refresh_live=true")
    assert res.status_code == 200
    data = res.json()
    assert called["flag"] is True
    assert data["live_refresh"] in ("ok", "triggered_0_found")


def test_search_employment_type_filter():
    res = client.get("/api/global/search?employment_type=Part-time")
    assert res.status_code == 200
    data = res.json()
    assert data["total"] >= 1
    for r in data["results"]:
        assert r["job"]["employment_type"] == "Part-time"


def test_search_limit_bounds_and_pagination():
    assert client.get("/api/global/search?limit=-1").status_code == 422
    assert client.get("/api/global/search?limit=5000").status_code == 422

    p1 = client.get("/api/global/search?limit=3&offset=0").json()
    p2 = client.get("/api/global/search?limit=3&offset=3").json()
    assert p1["total"] == 3
    assert p1["total_matches"] >= 6
    ids1 = {r["job"]["id"] for r in p1["results"]}
    ids2 = {r["job"]["id"] for r in p2["results"]}
    assert ids1.isdisjoint(ids2)


def test_search_escapes_like_wildcards():
    # '%' must NOT match every job as a wildcard
    res = client.get("/api/global/search?q=%25%25%25")
    assert res.status_code == 200
    assert res.json()["total"] == 0


# ==================== 1.2 ADMIN AUTH ON INGEST/RUN ====================

def test_ingest_run_requires_admin_key(monkeypatch):
    monkeypatch.setenv("JOB_ANALYZER_ADMIN_KEY", "secret-test-key")
    r_no_auth = client.post("/api/ingest/run")
    assert r_no_auth.status_code == 401

    r_bad_auth = client.post("/api/ingest/run", headers={"X-Admin-Key": "wrong"})
    assert r_bad_auth.status_code == 401

    from ingestion import pipeline
    monkeypatch.setattr(pipeline.ingestion_pipeline, "run_pipeline", lambda **kw: {"ok": True, **kw})
    r_ok = client.post("/api/ingest/run?limit=10&workers=2", headers={"X-Admin-Key": "secret-test-key"})
    assert r_ok.status_code == 200
    assert r_ok.json()["summary"]["limit_per_source"] == 10


# ==================== 1.3 SAMPLE JOBS EXCLUDED BY DEFAULT & GATED BY DEMO ====================

def test_sample_jobs_excluded_from_search_and_analytics():
    sample_job = NormalizedJob(
        id="sample-partner-demo-1",
        source="Skill.jobs",
        title="Sample Principal Astronaut",
        company=CompanyInfo(name="DemoCorp", verified=False),
        category_id=8,
        country="Bangladesh",
        location="Dhaka",
        salary=parse_salary("Tk. 900,000/month", "BDT"),
        apply_url="https://skill.jobs/job/demo-1",
        is_sample=True
    )
    upsert_jobs([sample_job])

    res_default = client.get("/api/global/search?q=Sample+Principal+Astronaut").json()
    assert res_default["total"] == 0

    res_demo = client.get("/api/global/search?q=Sample+Principal+Astronaut&demo=true").json()
    assert res_demo["total"] == 1
    assert res_demo["results"][0]["job"]["is_sample"] is True

    analytics = get_market_analytics()
    assert all(c["company"] != "DemoCorp" for c in analytics["top_companies"])


# ==================== 1.4 /api/jobs VALIDATION & WEIGHT NORMALIZATION ====================

def test_legacy_jobs_category_and_weight_validation(monkeypatch):
    assert client.get("/api/jobs?category_id=9999").status_code == 404
    assert client.get("/api/jobs?category_id=-1").status_code == 404
    assert client.get("/api/jobs?category_id=8&w_recency=-5").status_code == 422
    assert client.get("/api/jobs?category_id=8&w_salary=99").status_code == 422

    from app import bdjobs_client
    monkeypatch.setattr(bdjobs_client, "fetch_jobs_by_category", lambda *a, **kw: [])
    res = client.get("/api/jobs?category_id=8&w_recency=0.5&w_salary=0.5&w_profile=0.0&w_employer=0.0")
    assert res.status_code == 200
    data = res.json()
    assert data["data_freshness"] == "cached_fallback"
    assert abs(sum(data["weights_applied"].values()) - 1.0) < 1e-6


# ==================== 1.5 REMOTE REGION VALIDATION ====================

def test_remote_unknown_region_rejected():
    res = client.get("/api/global/remote?region=Narnia")
    assert res.status_code == 422


# ==================== 1.8 SCORER CANONICAL SALARY + SYNONYMS + VERIFIED ====================

def test_scorer_canonical_salary_and_skill_synonyms():
    scorer = JobScorer()
    j_usd_mo = NormalizedJob(
        id="sc-1", title="Backend Developer", company=CompanyInfo(name="Acme", verified=False),
        category_id=8, apply_url="https://example.com/1",
        skills_required=["JavaScript", "Machine Learning"],
        salary=parse_salary("$5,000/month", "USD")
    )
    j_bdt_mo = NormalizedJob(
        id="sc-2", title="Backend Developer", company=CompanyInfo(name="Acme", verified=False),
        category_id=8, apply_url="https://example.com/2",
        skills_required=["Rust"],
        salary=parse_salary("Tk. 75,000/month", "BDT")
    )
    assert scorer.calculate_salary_score(j_usd_mo) == 1.0
    assert scorer.calculate_salary_score(j_bdt_mo) == 1.0
    assert scorer.calculate_employer_score(j_usd_mo) == 0.80  # verified=False gives no +0.05 boost

    prof = UserProfile(skills=["JS", "ML"], experience_years=3.0)
    assert scorer.calculate_profile_match(j_usd_mo, prof) > scorer.calculate_profile_match(j_bdt_mo, prof)


# ==================== 1.9 REMOTE POLICY & ELIGIBILITY HONESTY ====================

def test_remote_within_germany_not_worldwide():
    wp, elig = classify_remote_policy(
        title="Backend Engineer",
        location="Berlin, remote within Germany",
        context="Work remotely within Germany."
    )
    assert wp == "Remote"
    assert elig.policy == "Country-Restricted"
    assert "Germany" in elig.allowed_countries
    cand_bd = evaluate_candidate_eligibility("Germany", wp, elig, "Bangladesh")
    assert cand_bd.is_eligible is False
    assert cand_bd.status == "ineligible"


def test_ambiguous_remote_not_marked_worldwide():
    wp, elig = classify_remote_policy(
        title="Software Engineer (Remote)",
        location="United States",
        context="Remote engineering team."
    )
    assert wp == "Remote"
    assert elig.policy != "Worldwide"
    cand_bd = evaluate_candidate_eligibility("United States", wp, elig, "Bangladesh")
    assert cand_bd.is_eligible is False


def test_hybrid_never_worldwide():
    wp, elig = classify_remote_policy(
        title="Engineer (Hybrid)",
        location="Worldwide Remote",
        context="Hybrid schedule."
    )
    assert wp == "Hybrid"
    assert elig.policy != "Worldwide"


# ==================== 1.10 EXPERIENCE CLASSIFICATION ====================

def test_experience_classification_from_title_and_unknown_fallback():
    assert classify_experience_level(ExperienceRequirement(), "Software Engineering Intern") == "Internship"
    assert classify_experience_level(ExperienceRequirement(), "Junior Python Developer") == "Junior"
    assert classify_experience_level(ExperienceRequirement(), "Senior Backend Engineer") == "Senior"
    assert classify_experience_level(ExperienceRequirement(), "Principal Systems Architect") == "Lead / Principal"
    assert classify_experience_level(ExperienceRequirement(), "Software Engineer") == "Unknown"


# ==================== 1.11 SALARY PARSING EDGE CASES ====================

def test_salary_parser_edge_cases():
    s_sgd = parse_salary("S$5,000 - 7,000/month", "USD")
    assert s_sgd.currency == "SGD"
    assert s_sgd.period == "Monthly"
    assert s_sgd.salary_usd_min == round(5000 * 12 * 0.76, 2)

    s_usd_mo = parse_salary("$5,000/month", "USD")
    assert s_usd_mo.period == "Monthly"
    assert s_usd_mo.salary_usd_min == 60000.0

    s_eur_mo = parse_salary("EUR 4000 monthly", "USD")
    assert s_eur_mo.currency == "EUR"
    assert s_eur_mo.period == "Monthly"
    assert s_eur_mo.salary_usd_min == round(4000 * 12 * 1.08, 2)

    s_gbp_mo = parse_salary("£3000/month", "USD")
    assert s_gbp_mo.currency == "GBP"
    assert s_gbp_mo.period == "Monthly"
    assert s_gbp_mo.salary_usd_min == round(3000 * 12 * 1.28, 2)

    s_lpa = parse_salary("12 - 18 LPA", "BDT")
    assert s_lpa.currency == "INR"
    assert s_lpa.min_salary == 1200000.0
    assert s_lpa.max_salary == 1800000.0

    s_year_noise = parse_salary("Salary 2026 budget 50000", "BDT")
    assert s_year_noise.min_salary == 50000.0
    assert s_year_noise.max_salary == 50000.0


# ==================== 1.12 TRACKER VALIDATION & ISOLATION ====================

def test_tracker_validation_and_user_isolation():
    # Invalid status
    assert client.post("/api/global/tracker", json={"job_id": "seed-cpp-ww", "status": "HACKED-STATUS", "score": 0.5}).status_code == 422
    # Out-of-range score
    assert client.post("/api/global/tracker", json={"job_id": "seed-cpp-ww", "status": "Saved", "score": 999}).status_code == 422
    # Non-existent job
    assert client.post("/api/global/tracker", json={"job_id": "does-not-exist-999", "status": "Saved", "score": 0.5}).status_code == 404

    # Per-user isolation
    assert client.post("/api/global/tracker", headers={"X-User-Id": "alice"}, json={"job_id": "seed-cpp-ww", "status": "Applied", "score": 0.8}).status_code == 200
    alice_items = client.get("/api/global/tracker", headers={"X-User-Id": "alice"}).json()["tracked_jobs"]
    bob_items = client.get("/api/global/tracker", headers={"X-User-Id": "bob"}).json()["tracked_jobs"]
    assert any(t["job_id"] == "seed-cpp-ww" for t in alice_items)
    assert not any(t["job_id"] == "seed-cpp-ww" for t in bob_items)

    # Delete
    assert client.delete("/api/global/tracker/seed-cpp-ww", headers={"X-User-Id": "alice"}).status_code == 200


# ==================== 1.13 ALERTS SQLITE SEPARATION & CRUD ====================

def test_alerts_isolation_and_crud():
    r = client.post("/api/global/alerts", headers={"X-User-Id": "userA"}, json={"title": "SOC Intern", "query": "SOC", "country": "Bangladesh"})
    assert r.status_code == 200
    sub_id = r.json()["alert"]["id"]

    user_a = client.get("/api/global/alerts", headers={"X-User-Id": "userA"}).json()["alerts"]
    user_b = client.get("/api/global/alerts", headers={"X-User-Id": "userB"}).json()["alerts"]
    assert any(a["id"] == sub_id for a in user_a)
    assert not any(a["id"] == sub_id for a in user_b)

    assert client.patch(f"/api/global/alerts/{sub_id}", headers={"X-User-Id": "userA"}, json={"is_active": False}).json()["alert"]["is_active"] is False
    assert client.delete(f"/api/global/alerts/{sub_id}", headers={"X-User-Id": "userA"}).status_code == 200


# ==================== 1.14 PASTE INGEST SIZE CAP & FACEBOOK COMPANY ====================

def test_paste_ingest_caps_and_facebook_company():
    oversized = "A" * 25000
    assert client.post("/api/ingest/linkedin", json={"text": oversized}).status_code == 422
    assert client.post("/api/ingest/facebook", json={"text": oversized}).status_code == 422

    fb_job = parse_pasted_facebook_text("Hiring React Developer at ProbeCorp. Apply: https://probecorp.io/jobs")
    assert fb_job is not None
    assert fb_job.company.name == "ProbeCorp"
    assert fb_job.is_user_submitted is True

    # User-submitted paste stays isolated from other users' public search
    client.post("/api/ingest/facebook", headers={"X-User-Id": "poster1"}, json={"text": "Hiring React Developer at ProbeCorp. Apply: https://probecorp.io/jobs"})
    other_search = client.get("/api/global/search?q=ProbeCorp", headers={"X-User-Id": "stranger"}).json()
    assert other_search["total"] == 0


# ==================== 1.15 APPLY URL VALIDATION ====================

@pytest.mark.parametrize("bad_url", ["javascript:alert(1)", "data:text/html,<script>alert(1)</script>", "not a url", "/relative/path"])
def test_apply_resolver_rejects_unsafe_urls(bad_url):
    res = client.post("/api/apply/resolve", json={"job_id": "x", "apply_url": bad_url})
    assert res.status_code == 400


# ==================== 1.16 TIMEZONE VALIDATION ====================

def test_timezone_validation_rejects_garbage():
    assert client.post("/api/feasibility/timezone", json={"candidate_timezone": "Mars/Olympus"}).status_code == 422
    assert client.post("/api/feasibility/timezone", json={"preferred_working_window": ["bad", "18:00"]}).status_code == 422
    assert client.post("/api/feasibility/timezone", json={"required_overlap_hours": -2}).status_code == 422
    assert client.post("/api/feasibility/timezone", json={"flexibility_tier": "INVALID_TIER"}).status_code == 422


# ==================== 1.17 / 1.18 / 1.24 COMPANIES SORT, REAL ANALYTICS MEDIAN, CORS ====================

def test_companies_numeric_salary_sort():
    res = client.get("/api/companies?sort_by=salary_desc").json()["companies"]
    assert len(res) > 0
    # "not verified" shouldn't outrank real $100K+ companies
    assert res[0]["salary_range"] != "not verified"


def test_analytics_real_median_and_cors():
    data = client.get("/api/analytics").json()
    assert data["salary_stats"]["sample_size"] > 0
    assert data["median_salary_bdt"] > 0

    evil_cors = client.get("/api/taxonomy", headers={"Origin": "https://evil.attacker.example"})
    assert evil_cors.headers.get("access-control-allow-origin") != "https://evil.attacker.example"
    assert evil_cors.headers.get("access-control-allow-origin") != "*"
