"""
Tests for Round 4 features:
- 2.1 Internship & Fresher Mode
- 2.2 Real Job Alerts with Email/Telegram Digest & Unsubscribe
- 2.3 Job Detail Drawer with Trust Panel
"""

from fastapi.testclient import TestClient

from app import app
from core import notifier

client = TestClient(app)


# ==================== 2.1 INTERNSHIP & FRESHER MODE ====================

def test_internship_and_fresher_mode_filters_and_prioritizes():
    res = client.get("/api/global/search?internship_mode=true&candidate_origin=Bangladesh")
    assert res.status_code == 200
    data = res.json()
    assert data["internship_mode"] is True
    assert data["total"] >= 1
    for r in data["results"]:
        job = r["job"]
        assert job["experience_level"] in ("Internship", "Entry Level", "Junior")
        assert job["candidate_eligibility"]["is_eligible"] is True
    # Internship listing should rank at top
    assert data["results"][0]["job"]["experience_level"] == "Internship"


# ==================== 2.2 REAL ALERTS WITH DIGEST & UNSUBSCRIBE ====================

def test_alert_channel_validation():
    bad_email = client.post(
        "/api/global/alerts",
        headers={"X-User-Id": "r4_user1"},
        json={"title": "Bad Email", "query": "Python", "notify_channel": "email", "notify_target": "not-an-email"}
    )
    assert bad_email.status_code == 422

    bad_tg = client.post(
        "/api/global/alerts",
        headers={"X-User-Id": "r4_user1"},
        json={"title": "Bad TG", "query": "Python", "notify_channel": "telegram", "notify_target": "abc"}
    )
    assert bad_tg.status_code == 422


def test_alert_evaluate_digest_dedup_and_unsubscribe(monkeypatch):
    sent_calls = []

    def fake_send_email(to_email: str, subject: str, body: str):
        sent_calls.append({"to": to_email, "subject": subject, "body": body})
        return {"sent": True, "channel": "email"}

    monkeypatch.setattr(notifier, "send_email_digest", fake_send_email)

    sub_res = client.post(
        "/api/global/alerts",
        headers={"X-User-Id": "r4_digest_user"},
        json={
            "title": "BD Python Internships",
            "query": "Intern",
            "country": "Bangladesh",
            "remote_only": False,
            "notify_channel": "email",
            "notify_target": "student@example.com"
        }
    )
    assert sub_res.status_code == 200
    sub = sub_res.json()["alert"]
    assert sub["unsubscribe_token"]

    # First evaluation finds matches and dispatches digest
    eval1 = client.post("/api/global/alerts/evaluate", headers={"X-User-Id": "r4_digest_user"})
    assert eval1.status_code == 200
    d1 = eval1.json()
    assert d1["new_matches_count"] >= 1
    assert len(sent_calls) == 1
    assert "unsubscribe" in sent_calls[0]["body"].lower()

    # Second evaluation must NOT re-alert on already seen jobs
    eval2 = client.post("/api/global/alerts/evaluate", headers={"X-User-Id": "r4_digest_user"})
    assert eval2.status_code == 200
    assert eval2.json()["new_matches_count"] == 0

    # Digest endpoint lists unread matches and marks them read
    dig = client.get("/api/global/alerts/digest?mark_read=true", headers={"X-User-Id": "r4_digest_user"})
    assert dig.status_code == 200
    assert dig.json()["unread_count"] >= 1
    assert len(dig.json()["matches"]) >= 1

    dig_after = client.get("/api/global/alerts/digest", headers={"X-User-Id": "r4_digest_user"})
    assert dig_after.json()["unread_count"] == 0

    # Unsubscribe pauses subscription
    unsub = client.get(f"/api/global/alerts/unsubscribe/{sub['unsubscribe_token']}")
    assert unsub.status_code == 200
    assert unsub.json()["is_active"] is False


# ==================== 2.3 JOB DETAIL DRAWER WITH TRUST PANEL ====================

def test_job_detail_trust_panel_complete():
    res = client.get("/api/jobs/seed-swe-us/detail?candidate_origin=Bangladesh&candidate_timezone=Asia/Dhaka&skills=Java,Go&experience=4.0")
    assert res.status_code == 200
    data = res.json()

    assert data["job"]["id"] == "seed-swe-us"
    assert "recency_score" in data["score"]
    assert "salary_score" in data["score"]
    assert "profile_match_score" in data["score"]
    assert "employer_score" in data["score"]

    tp = data["trust_panel"]
    assert tp["is_sample"] is False
    assert tp["source"] == "Stripe (Greenhouse)"
    assert tp["last_verified_at"] is not None
    assert "reason" in tp["eligibility"]
    assert tp["salary_canonical"]["annual_usd_min"] == 160000
    assert tp["salary_canonical"]["monthly_bdt_min"] > 0
    assert tp["timezone_feasibility"]["zones"]["candidate_zone"] == "Asia/Dhaka"
    assert data["application_flow"]["platform_name"] == "Greenhouse"


def test_job_detail_not_found():
    assert client.get("/api/jobs/non-existent-id-999/detail").status_code == 404
