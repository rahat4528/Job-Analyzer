import time
import json
import os
import argparse
from datetime import datetime, timezone
try:
    from tabulate import tabulate
except ImportError:
    def tabulate(rows, headers=(), tablefmt=None):
        lines = []
        if headers:
            lines.append(" | ".join(str(h) for h in headers))
            lines.append("-" * len(lines[0]))
        for row in rows:
            lines.append(" | ".join(str(c) for c in row))
        return "\n".join(lines)

from core.models import UserProfile, ScoringWeights
from core.db import (
    init_db, upsert_jobs, list_alert_subscriptions,
    record_alert_match, search_global_jobs
)
from ingestion.bdjobs_client import BDJobsClient
from scoring.scorer import JobScorer

def _default_watcher_config() -> dict:
    return {
        "categories": [int(x) for x in os.environ.get("WATCHER_CATEGORIES", "8").split(",") if x.strip()],
        "skills": [s.strip() for s in os.environ.get("WATCHER_SKILLS", "Python,SQL").split(",") if s.strip()],
        "experience": float(os.environ.get("WATCHER_EXPERIENCE", "1.0")),
        "threshold": float(os.environ.get("WATCHER_THRESHOLD", "0.75")),
    }

def run_watcher(
    categories=None,
    skills=None,
    experience=None,
    threshold=None,
    interval_seconds=3600,
    run_once=True
):
    init_db()
    cfg = _default_watcher_config()
    categories = categories or cfg["categories"]
    skills = skills if skills is not None else cfg["skills"]
    experience = experience if experience is not None else cfg["experience"]
    threshold = threshold if threshold is not None else cfg["threshold"]

    client = BDJobsClient()
    scorer = JobScorer()

    profile = UserProfile(
        target_category_ids=categories,
        skills=skills,
        experience_years=experience
    )

    print(f"=== Job-Analyzer Automated Watcher ===")
    print(f"Monitoring Categories: {categories}")
    print(f"Threshold: Score >= {threshold}")
    print(f"Profile: Exp {experience}y | Skills: {skills}\n")

    while True:
        all_new_alerts = []
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        print(f"[{now_str}] Polling live job portals & evaluating subscriptions...")

        for cat_id in categories:
            jobs = client.fetch_jobs_by_category(cat_id, page=1, rpp=50)
            if jobs:
                upsert_jobs(jobs)

            ranked = scorer.rank_jobs(jobs, profile)
            high_scorers = [item for item in ranked if item.score.final_score >= threshold]

            for item in high_scorers:
                inserted = record_alert_match(
                    job_id=item.job.id,
                    title=item.job.title,
                    company=item.job.company.name,
                    category=item.job.category_name,
                    score=item.score.final_score,
                    explanation=item.score.explanation,
                    salary=item.job.salary.raw_text,
                    apply_url=item.job.apply_url,
                    owner_id="default"
                )
                if inserted:
                    all_new_alerts.append({
                        "timestamp": now_str,
                        "job_id": item.job.id,
                        "title": item.job.title,
                        "company": item.job.company.name,
                        "category": item.job.category_name,
                        "score": item.score.final_score,
                        "salary": item.job.salary.raw_text,
                        "apply_url": item.job.apply_url
                    })

        # Evaluate active user alert subscriptions against live SQLite catalog
        subs = [s for s in list_alert_subscriptions() if s.get("is_active")]
        for sub in subs:
            matched_jobs = search_global_jobs(
                q=sub.get("query") or None,
                country=sub.get("country") if sub.get("country") != "Worldwide" else None,
                workplace_type="Remote" if sub.get("remote_only") else None,
                experience_level=sub.get("experience_level") if sub.get("experience_level") not in (None, "Any") else None,
                limit=25
            )
            for mj in matched_jobs:
                inserted = record_alert_match(
                    job_id=mj.id,
                    title=mj.title,
                    company=mj.company.name,
                    category=mj.category_name,
                    score=1.0,
                    explanation=f"Matched subscription: {sub.get('title')}",
                    salary=mj.salary.raw_text,
                    apply_url=mj.apply_url,
                    subscription_id=sub.get("id"),
                    owner_id=sub.get("owner_id", "default")
                )
                if inserted:
                    all_new_alerts.append({
                        "timestamp": now_str,
                        "job_id": mj.id,
                        "title": mj.title,
                        "company": mj.company.name,
                        "category": mj.category_name,
                        "score": 1.0,
                        "salary": mj.salary.raw_text,
                        "apply_url": mj.apply_url
                    })

        print(f" -> Recorded {len(all_new_alerts)} newly matched alert notifications in SQLite.")

        if all_new_alerts:
            table_data = [
                [a['title'][:32], a['company'][:20], a['category'][:18], a['salary'][:20], f"{a['score']:.3f}", a['apply_url']]
                for a in all_new_alerts[:10]
            ]
            print(tabulate(table_data, headers=["Title", "Company", "Category", "Salary", "Score", "Apply Link"], tablefmt="github"))

        if run_once:
            print("\nWatcher single pass complete. Alert matches stored in SQLite.")
            break

        print(f"Sleeping for {interval_seconds} seconds...\n")
        time.sleep(interval_seconds)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Job-Analyzer automated watcher")
    parser.add_argument("--categories", nargs="+", type=int, default=None, help="Category IDs to monitor")
    parser.add_argument("--skills", type=str, default=None, help="Comma-separated skills")
    parser.add_argument("--experience", type=float, default=None, help="Years of experience")
    parser.add_argument("--threshold", type=float, default=None, help="Minimum score threshold")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in background")
    parser.add_argument("--interval", type=int, default=3600, help="Polling interval in seconds")

    args = parser.parse_args()
    skills_list = [s.strip() for s in args.skills.split(",") if s.strip()] if args.skills else None

    run_watcher(
        categories=args.categories,
        skills=skills_list,
        experience=args.experience,
        threshold=args.threshold,
        interval_seconds=args.interval,
        run_once=not args.daemon
    )
