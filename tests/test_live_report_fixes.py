"""
Regression tests verifying every fix from the live-site error report (b585859 -> 4.1.0).
"""
import os
import pytest
from fastapi.testclient import TestClient

from app import app
from core.db import upsert_jobs, backfill_experience_levels, backfill_salaries_and_regions, get_connection
from core.models import (
    NormalizedJob, CompanyInfo, RemoteEligibility, CandidateEligibility
)
from core.normalizer import parse_salary, parse_experience, classify_experience_level

client = TestClient(app)


def _seed_extra(
    job_id: str,
    title: str,
    company: str = "Acme Corp",
    source: str = "Remote OK",
    country: str = "United States",
    location: str = "New York, USA",
    workplace_type: str = "On-site",
    remote_policy: str = "Not Remote",
    skills=None,
    salary_str: str = "$60,000/yr",
    exp_str: str = "",
    context: str = "",
    employment_type: str = "Full-time",
):
    sal = parse_salary(salary_str, "USD")
    exp = parse_experience(exp_str)
    lvl = classify_experience_level(exp, title, context)
    is_ww = remote_policy == "Worldwide"
    return NormalizedJob(
        id=job_id,
        source=source,
        title=title,
        company=CompanyInfo(name=company, tier="Corporate", verified=True),
        category_id=8,
        category_name="IT/Telecommunication",
        country=country,
        city=location.split(",")[0].strip(),
        location=location,
        region="North America" if country == "United States" else "Worldwide",
        workplace_type=workplace_type,
        remote_type="REMOTE" if workplace_type == "Remote" else "ONSITE",
        remote_eligibility=RemoteEligibility(policy=remote_policy, accepts_international=is_ww),
        candidate_eligibility=CandidateEligibility(
            is_eligible=(country == "Bangladesh" or is_ww),
            status="eligible" if (country == "Bangladesh" or is_ww) else "conditional",
            reason="Regression seed",
        ),
        experience=exp,
        experience_level=lvl,
        salary=sal,
        employment_type=employment_type,
        skills_required=skills or [],
        job_context=context or f"{title} at {company}.",
        apply_url=f"https://example.com/jobs/{job_id}",
        source_reliability="major_board",
        is_sample=False,
    )


def test_core_queries_return_relevant_results():
    for query in ["Python", "python", "Developer", "Java", "Intern", "C++ Developer"]:
        res = client.get(f"/api/global/search?q={query.replace('+', '%2B')}")
        assert res.status_code == 200
        data = res.json()
        assert data["total_matches"] > 0, f"Expected >0 matches for q={query}"


def test_search_word_boundary_blocks_associate_for_soc():
    extra = _seed_extra(
        "reg-assoc-1",
        "People Operations Associate",
        company="OpsCo",
        context="Supporting HR operations and onboarding.",
    )
    upsert_jobs([extra])
    try:
        res = client.get("/api/global/search?q=SOC")
        assert res.status_code == 200
        titles = [r["job"]["title"] for r in res.json()["results"]]
        assert "People Operations Associate" not in titles
        assert any("SOC" in t for t in titles)
    finally:
        conn = get_connection()
        conn.cursor().execute("DELETE FROM jobs WHERE id = 'reg-assoc-1'")
        conn.commit()
        conn.close()


def test_experience_classification_does_not_inflate_entry_level():
    tax_mgr = _seed_extra("reg-tax-mgr", "Tax Manager", exp_str="")
    underwriter = _seed_extra("reg-uw-1", "Mortgage Underwriter - Reverse", exp_str="")
    mentor = _seed_extra(
        "reg-mentor-1",
        "Remote Market Mentor",
        workplace_type="Remote",
        remote_policy="Worldwide",
        exp_str="0 to 1 year",
    )
    assert tax_mgr.experience_level in ("Senior", "Lead / Principal")
    assert tax_mgr.experience.min_years is None
    assert underwriter.experience_level in ("Unknown", "Mid Level")

    upsert_jobs([tax_mgr, underwriter, mentor])
    try:
        res = client.get("/api/global/search?internship_mode=true&candidate_origin=Bangladesh")
        assert res.status_code == 200
        titles = [r["job"]["title"] for r in res.json()["results"]]
        assert "Tax Manager" not in titles
        assert "Mortgage Underwriter - Reverse" not in titles
        assert "Remote Market Mentor" not in titles
        assert any("Intern" in t for t in titles)
    finally:
        conn = get_connection()
        conn.cursor().execute("DELETE FROM jobs WHERE id IN ('reg-tax-mgr', 'reg-uw-1', 'reg-mentor-1')")
        conn.commit()
        conn.close()


def test_recommendations_rank_python_jobs_first():
    res = client.get(
        "/api/global/recommendations?skills=Python&experience=0.5&education=CSE%20Student&candidate_origin=Bangladesh"
    )
    assert res.status_code == 200
    results = res.json()["results"]
    assert len(results) > 0
    top = results[0]["job"]
    hay = f"{top['title']} {' '.join(top['skills_required'])} {top['job_context']}".lower()
    assert "python" in hay


def test_auto_live_refresh_triggers_on_empty_query(monkeypatch):
    from ingestion import aggregator
    called = {"count": 0}

    def fake_fetch_all(**kwargs):
        called["count"] += 1
        return []

    monkeypatch.setenv("JOB_ANALYZER_ALLOW_AUTO_REFRESH", "1")
    monkeypatch.setattr(aggregator.global_aggregator, "fetch_all", fake_fetch_all)

    res = client.get("/api/global/search?q=ZyzzxUnseenRole991")
    assert res.status_code == 200
    data = res.json()
    assert called["count"] == 1
    assert data["live_refresh"] == "triggered_0_found"

    # Subsequent identical empty query uses 300s TTL cache rather than hammering upstream
    res2 = client.get("/api/global/search?q=ZyzzxUnseenRole991")
    assert res2.status_code == 200
    assert called["count"] == 1
    assert res2.json()["live_refresh"] == "cached_empty"


def test_demo_flag_separates_sample_results():
    res_live = client.get("/api/global/search?limit=50")
    res_demo = client.get("/api/global/search?limit=50&demo=true")
    assert res_live.status_code == 200
    assert res_demo.status_code == 200
    live_data = res_live.json()
    demo_data = res_demo.json()
    assert demo_data["demo"] is True
    assert demo_data["total_matches"] > live_data["total_matches"]
    assert any(r["job"]["is_sample"] is True for r in demo_data["results"])


def test_companies_search_finds_live_db_employers():
    google_job = _seed_extra(
        "reg-google-1",
        "Software Engineer, Search",
        company="Google",
        source="CompanyCareerPage",
        country="United States",
        location="Mountain View, CA",
    )
    upsert_jobs([google_job])
    try:
        res = client.get("/api/companies?q=google")
        assert res.status_code == 200
        names = [c["name"].lower() for c in res.json()["companies"]]
        assert "google" in names

        detail_res = client.get("/api/companies/Google")
        assert detail_res.status_code == 200
        assert detail_res.json()["live_openings_count"] >= 1
    finally:
        conn = get_connection()
        conn.cursor().execute("DELETE FROM jobs WHERE id = 'reg-google-1'")
        conn.commit()
        conn.close()


def test_robots_security_headers_version_and_source_health():
    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Disallow: /api/" in robots.text

    home = client.get("/")
    assert home.status_code == 200
    assert home.headers.get("x-content-type-options") == "nosniff"
    assert home.headers.get("x-frame-options") in ("DENY", "SAMEORIGIN")
    assert "strict-transport-security" in {k.lower() for k in home.headers.keys()}
    csp = {k.lower(): v for k, v in home.headers.items()}.get("content-security-policy", "")
    assert "connect-src" in csp and "font-src" in csp
    assert home.headers.get("access-control-allow-origin") != "*"
    assert "btn-theme-toggle" in home.text
    assert 'id="app-core-styles"' not in home.text

    hz = client.get("/healthz")
    assert hz.status_code == 200
    assert hz.json()["version"] == "4.2.0"

    sh = client.get("/api/sources/health")
    assert sh.status_code == 200
    assert "live_db_jobs_count" in sh.json()

    search_sh = client.get("/api/global/search?q=engineer").json()["source_health"]
    assert "_summary" in search_sh
    assert search_sh["_summary"]["active_sources_count"] == sh.json()["active_sources_count"]


def test_unblocked_sites_cors_apply_fallbacks_and_connectors():
    from core.apply_resolver import apply_resolver
    from ingestion.pipeline import ingestion_pipeline
    from core.source_registry import source_registry

    cors_res = client.get("/api/taxonomy", headers={"Origin": "https://job-analyzer-preview123.vercel.app"})
    assert cors_res.status_code == 200
    assert cors_res.headers.get("access-control-allow-origin") == "https://job-analyzer-preview123.vercel.app"

    resolved = apply_resolver.resolve_application(
        job_id="fb-test-1",
        apply_url="https://www.linkedin.com/jobs/view/123456",
        job_title="Python Developer",
        company_name="Stripe",
        location="Remote",
        skills=["Python"],
    )
    assert len(resolved.fallback_urls) >= 1
    assert any("google.com/search" in f["url"] for f in resolved.fallback_urls)

    for src_id in ("remoteok", "himalayas", "workingnomads"):
        src = source_registry.get_source(src_id)
        assert src is not None
        assert ingestion_pipeline._get_connector_for_source(src) is not None
