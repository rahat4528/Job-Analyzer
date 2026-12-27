"""
Tests for Round 5 features:
- 2.4 Resume/Profile Import + Skill-Gap Analysis (per-job & market-level)
- 2.5 Pipeline Board Dates & Stage History
- 2.7 Bangladesh Market Analytics Slice
- 2.9 Company Detail Pages with Real Live Openings
"""

from fastapi.testclient import TestClient

from app import app
from core.db import upsert_jobs
from core.models import NormalizedJob, CompanyInfo
from core.normalizer import parse_salary

client = TestClient(app)


# ==================== 2.4 RESUME IMPORT & SKILL-GAP ANALYSIS ====================

def test_resume_import_extracts_skills_experience_and_market_gap():
    cv_text = """
    CSE Student, Final Year B.Sc. in Computer Science.
    2 years of experience building backend APIs and data pipelines.
    Skills: Python, FastAPI, Docker, PostgreSQL, Git, SIEM.
    """
    res = client.post("/api/profile/resume", json={"text": cv_text})
    assert res.status_code == 200
    data = res.json()
    assert "Python" in data["skills"]
    assert "FastAPI" in data["skills"]
    assert "Docker" in data["skills"]
    assert data["experience_years"] == 2.0
    assert "Student" in data["education_level"]

    gap = data["market_skill_gap"]
    assert gap["covered_count"] >= 2
    assert any(m["skill"] == "SQL" for m in gap["missing_high_impact_skills"])


def test_job_detail_includes_per_job_skill_gap():
    res = client.get("/api/jobs/seed-swe-us/detail?skills=Java")
    assert res.status_code == 200
    sg = res.json()["skill_gap"]
    assert "Java" in sg["matched_skills"]
    assert "Go" in sg["missing_skills"]
    assert sg["total_required"] >= 2


# ==================== 2.5 TRACKER DATES & HISTORY ====================

def test_tracker_dates_and_stage_history():
    p1 = client.post(
        "/api/global/tracker",
        headers={"X-User-Id": "r5_hist_user"},
        json={
            "job_id": "seed-intern-bd",
            "status": "Applied",
            "application_date": "2026-12-20",
            "followup_date": "2026-12-27",
            "notes": "Submitted CV",
            "score": 0.9
        }
    )
    assert p1.status_code == 200

    p2 = client.post(
        "/api/global/tracker",
        headers={"X-User-Id": "r5_hist_user"},
        json={"job_id": "seed-intern-bd", "status": "Interview", "interview_date": "2026-12-30", "score": 0.95}
    )
    assert p2.status_code == 200

    hist = client.get("/api/global/tracker/history?job_id=seed-intern-bd", headers={"X-User-Id": "r5_hist_user"}).json()["history"]
    assert len(hist) >= 2
    assert hist[0]["to_status"] == "Interview"
    assert hist[0]["from_status"] == "Applied"


# ==================== 2.7 BANGLADESH MARKET ANALYTICS ====================

def test_bangladesh_market_analytics_slice():
    res = client.get("/api/analytics/bangladesh")
    assert res.status_code == 200
    data = res.json()
    assert data["local_bd_openings"] >= 3
    assert data["worldwide_remote_eligible_openings"] >= 4
    assert data["bd_local_monthly_bdt"]["sample_size"] >= 3
    assert data["bd_local_monthly_bdt"]["median"] > 0
    assert len(data["top_categories"]) >= 1
    assert len(data["top_employers"]) >= 1


# ==================== 2.9 COMPANY DETAIL WITH LIVE OPENINGS ====================

def test_company_detail_returns_live_openings_and_excludes_sample():
    # Insert one real live job and one sample job for Basecamp
    real_job = NormalizedJob(
        id="live-basecamp-1",
        source="Basecamp Careers",
        title="Product Designer",
        company=CompanyInfo(name="Basecamp", tier="Corporate", verified=True),
        country="United States",
        location="Worldwide Remote",
        workplace_type="Remote",
        salary=parse_salary("$150,000/yr", "USD"),
        apply_url="https://basecamp.com/about/jobs/designer",
        is_sample=False
    )
    sample_job = NormalizedJob(
        id="sample-basecamp-curated",
        source="CompanyCareerPage",
        title="Sample Role Should Be Hidden",
        company=CompanyInfo(name="Basecamp", tier="Corporate", verified=False),
        country="United States",
        location="Worldwide Remote",
        workplace_type="Remote",
        apply_url="https://basecamp.com/about/jobs",
        is_sample=True
    )
    upsert_jobs([real_job, sample_job])

    res = client.get("/api/companies/Basecamp")
    assert res.status_code == 200
    data = res.json()
    assert data["company"]["name"] == "Basecamp"
    assert data["live_openings_count"] >= 1
    titles = [j["title"] for j in data["live_openings"]]
    assert "Product Designer" in titles
    assert "Sample Role Should Be Hidden" not in titles


def test_company_detail_not_found():
    assert client.get("/api/companies/NonExistentCompanyXYZ").status_code == 404
