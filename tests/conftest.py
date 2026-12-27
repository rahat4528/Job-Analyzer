import os
import tempfile
from datetime import datetime, timezone, timedelta
import pytest

# Must be configured BEFORE importing app or core.db
_TEST_DIR = tempfile.mkdtemp(prefix="job_analyzer_test_")
_TEST_DB = os.path.join(_TEST_DIR, "test_jobs.db")
os.environ["JOB_ANALYZER_TESTING"] = "1"
os.environ["JOB_ANALYZER_DISABLE_BOOT_INGEST"] = "1"
os.environ["JOB_ANALYZER_DB_PATH"] = _TEST_DB

from core.db import init_db, upsert_jobs
from core.models import (
    NormalizedJob, CompanyInfo, SalaryInfo, ExperienceRequirement,
    RemoteEligibility, CandidateEligibility
)
from core.normalizer import parse_salary, parse_experience, classify_experience_level
from core.source_registry import source_registry


def _make_job(
    job_id: str,
    title: str,
    company: str,
    source: str,
    country: str,
    location: str,
    workplace_type: str = "On-site",
    remote_policy: str = "Not Remote",
    skills=None,
    salary_str: str = "Negotiable",
    default_currency: str = "USD",
    exp_str: str = "",
    category_id: int = 8,
    category_name: str = "IT/Telecommunication",
    visa: bool = False,
    apply_url: str = "https://boards.greenhouse.io/example/jobs/1",
    tier: str = "Corporate",
    reliability: str = "major_board",
    days_ago: int = 1,
    context: str = "",
    employment_type: str = "Full-time",
) -> NormalizedJob:
    now = datetime.now(timezone.utc)
    sal = parse_salary(salary_str, default_currency)
    exp = parse_experience(exp_str)
    exp_lvl = classify_experience_level(exp, title, context)
    is_ww = remote_policy == "Worldwide"
    elig = RemoteEligibility(
        policy=remote_policy,
        accepts_international=is_ww or visa,
        visa_sponsorship=visa,
    )
    cand = CandidateEligibility(
        is_eligible=(country == "Bangladesh" or is_ww or visa),
        status="eligible" if (country == "Bangladesh" or is_ww or visa) else "conditional",
        reason="Test seeded job"
    )
    return NormalizedJob(
        id=job_id,
        source=source,
        title=title,
        company=CompanyInfo(name=company, tier=tier, verified=True),
        category_id=category_id,
        category_name=category_name,
        country=country,
        city=location.split(",")[0].strip(),
        location=location,
        region="Europe" if country in {"Germany", "United Kingdom", "France"} else "Worldwide",
        workplace_type=workplace_type,
        remote_type="REMOTE" if workplace_type == "Remote" else ("HYBRID" if workplace_type == "Hybrid" else "ONSITE"),
        remote_eligibility=elig,
        candidate_eligibility=cand,
        publish_date=now - timedelta(days=days_ago),
        deadline=now + timedelta(days=20),
        experience=exp,
        experience_level=exp_lvl,
        salary=sal,
        employment_type=employment_type,
        skills_required=skills or [],
        job_context=context or f"{title} at {company} in {location}.",
        apply_url=apply_url,
        source_reliability=reliability,
        is_sample=False,
    )


@pytest.fixture(scope="session", autouse=True)
def seed_hermetic_database():
    init_db()
    # Ensure >= 32 active sources in in-memory registry for diagnostic assertions
    for idx, src in enumerate(source_registry.get_all_sources()):
        if idx < 34 and src.status != "ACTIVE":
            source_registry.update_source_status(src.id, "ACTIVE", jobs_found=10, jobs_deduped=10, http_status=200)

    seed_jobs = [
        _make_job("seed-cyber-ww", "Cybersecurity Analyst (SOC)", "Proton", "Remote OK", "Worldwide", "Worldwide Remote", "Remote", "Worldwide", ["Cybersecurity", "SIEM", "SOC", "Python"], "$110,000 - $140,000/yr", "USD", "2 to 4 years", apply_url="https://remoteok.com/remote-jobs/proton-cybersecurity-analyst"),
        _make_job("seed-cpp-ww", "C++ Developer (Systems)", "JetBrains", "We Work Remotely", "Worldwide", "Worldwide Remote", "Remote", "Worldwide", ["C++", "Linux", "CMake"], "$120,000 - $160,000/yr", "USD", "3 to 6 years", apply_url="https://weworkremotely.com/remote-jobs/jetbrains-cpp-developer"),
        _make_job("seed-java-in", "Java Developer (Spring Boot)", "Razorpay", "Indeed", "India", "Bangalore, India", "On-site", "Not Remote", ["Java", "Spring Boot", "SQL"], "24 - 36 LPA", "INR", "2 to 5 years", apply_url="https://in.indeed.com/viewjob?jk=razorpay-java"),
        _make_job("seed-swe-us", "Software Engineer, Core Infra", "Stripe", "Stripe (Greenhouse)", "United States", "San Francisco, CA, USA", "Hybrid", "Country-Restricted", ["Go", "Java", "Distributed Systems"], "$160,000 - $210,000/yr", "USD", "3 to 6 years", visa=True, tier="MNC", reliability="official_career_page", apply_url="https://boards.greenhouse.io/stripe/jobs/1001"),
        _make_job("seed-ml-de", "Machine Learning Engineer", "Aleph Alpha", "Arbeitnow Global Board", "Germany", "Berlin, Germany", "Hybrid", "Country-Restricted", ["Python", "PyTorch", "Machine Learning"], "€85,000 - €110,000/yr", "EUR", "3 to 5 years", visa=True, apply_url="https://www.arbeitnow.com/jobs/aleph-ml-de"),
        _make_job("seed-da-sg", "Data Analyst", "Grab", "Indeed", "Singapore", "Singapore", "On-site", "Not Remote", ["SQL", "Python", "Tableau"], "S$7,000 - S$9,500/month", "SGD", "1 to 3 years", visa=True, tier="MNC", apply_url="https://sg.indeed.com/viewjob?jk=grab-da-sg"),
        _make_job("seed-fe-ww", "Frontend Developer (React / Next.js)", "Vercel", "We Work Remotely", "Worldwide", "Worldwide Remote", "Remote", "Worldwide", ["React", "TypeScript", "Next.js"], "$130,000 - $170,000/yr", "USD", "3 to 5 years", tier="MNC", apply_url="https://weworkremotely.com/remote-jobs/vercel-frontend"),
        _make_job("seed-be-uk", "Backend Developer (Python)", "Monzo", "Monzo (Greenhouse)", "United Kingdom", "London, United Kingdom", "Hybrid", "Country-Restricted", ["Python", "Go", "PostgreSQL"], "£75,000 - £95,000/yr", "GBP", "3 to 5 years", visa=True, tier="Financial Institution", reliability="official_career_page", apply_url="https://boards.greenhouse.io/monzo/jobs/2001"),
        _make_job("seed-ai-ww", "AI Engineer (LLM & Agents)", "Anthropic", "Anthropic (Greenhouse)", "Worldwide", "Worldwide Remote", "Remote", "Worldwide", ["Python", "PyTorch", "LLM"], "$180,000 - $240,000/yr", "USD", "3 to 7 years", tier="MNC", reliability="official_career_page", apply_url="https://boards.greenhouse.io/anthropic/jobs/3001"),
        _make_job("seed-intern-bd", "Software Engineering Intern", "Brain Station 23", "BDJobs", "Bangladesh", "Dhaka, Bangladesh", "On-site", "Not Remote", ["Python", "SQL", "Git"], "Tk. 25,000 - 35,000", "BDT", "0 to 1 year", tier="Conglomerate", employment_type="Internship", apply_url="https://jobs.bdjobs.com/jobdetails.asp?id=99001"),
        _make_job("seed-bd-senior", "Senior Python Architect", "Enosis Solutions", "BDJobs", "Bangladesh", "Dhaka, Bangladesh", "On-site", "Not Remote", ["Python", "FastAPI", "AWS"], "Tk. 120,000 - 160,000", "BDT", "5 to 8 years", tier="Corporate", apply_url="https://jobs.bdjobs.com/jobdetails.asp?id=99002"),
        _make_job("seed-bd-health", "Clinical Research Medical Officer", "Square Pharmaceuticals", "BDJobs", "Bangladesh", "Dhaka, Bangladesh", "On-site", "Not Remote", ["Clinical Trials", "Medical Affairs"], "Tk. 60,000 - 85,000", "BDT", "2 to 4 years", category_id=11, category_name="Healthcare/Medical", tier="Conglomerate", apply_url="https://jobs.bdjobs.com/jobdetails.asp?id=99011"),
        _make_job("seed-pt-remote", "Part-time React Consultant", "Remote Co", "Remote OK", "Worldwide", "Worldwide Remote", "Remote", "Worldwide", ["React", "JavaScript"], "$4,000 - $5,000/month", "USD", "2 to 4 years", employment_type="Part-time", apply_url="https://remoteok.com/remote-jobs/remoteco-react-pt"),
        _make_job("seed-eu-restricted", "Senior Go Engineer", "EuroCloud", "Arbeitnow Global Board", "Germany", "Berlin, remote within Germany", "Remote", "Country-Restricted", ["Go", "Kubernetes"], "€80,000/yr", "EUR", "4+ years", context="Remote within Germany only.", apply_url="https://www.arbeitnow.com/jobs/eurocloud-go"),
    ]
    # Add explicit restriction on seed-eu-restricted
    seed_jobs[-1].remote_eligibility.allowed_countries = ["Germany"]
    seed_jobs[-1].remote_eligibility.accepts_international = False
    seed_jobs[-1].candidate_eligibility.is_eligible = False
    seed_jobs[-1].candidate_eligibility.status = "ineligible"

    upsert_jobs(seed_jobs)
    yield
