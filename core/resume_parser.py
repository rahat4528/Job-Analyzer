"""
Resume / Profile Import & Skill-Gap Analyzer
Extracts canonical technical skills, experience years, and education cues from pasted CV text,
and computes both per-job skill gaps and aggregate gaps against empirical market demand.
"""

import json
import os
import re
from typing import Any, Dict, List, Optional

INSIGHTS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "reports",
    "market_insights.json"
)

CANONICAL_SKILLS: Dict[str, List[str]] = {
    "Python": [r"\bpython\b"],
    "SQL": [r"\bsql\b"],
    "Java": [r"\bjava\b"],
    "C++": [r"\bc\+\+", r"\bcpp\b"],
    "C#": [r"\bc\#", r"\bcsharp\b"],
    "C": [r"\bc\s*/\s*c\+\+", r"(?<![\w\+\#])c(?![\w\+\#])"],
    "JavaScript": [r"\bjavascript\b", r"\bjs\b"],
    "TypeScript": [r"\btypescript\b", r"\bts\b"],
    "React": [r"\breact(?:\.js|js)?\b"],
    "Next.js": [r"\bnext(?:\.js|js)\b"],
    "Node.js": [r"\bnode(?:\.js|js)?\b"],
    "FastAPI": [r"\bfastapi\b"],
    "Django": [r"\bdjango\b"],
    "Flask": [r"\bflask\b"],
    "Spring Boot": [r"\bspring\s*boot\b", r"\bspring\b"],
    "Go": [r"\bgolang\b"],
    "Rust": [r"\brust\b"],
    "R": [r"\br\s+studio\b", r"\brstudio\b"],
    "Pandas": [r"\bpandas\b"],
    "NumPy": [r"\bnumpy\b"],
    "Scikit-learn": [r"\bscikit[\s\-]?learn\b", r"\bsklearn\b"],
    "PyTorch": [r"\bpytorch\b"],
    "TensorFlow": [r"\btensorflow\b"],
    "Keras": [r"\bkeras\b"],
    "XGBoost": [r"\bxgboost\b"],
    "Hugging Face": [r"\bhugging\s*face\b", r"\btransformers\b"],
    "LangChain": [r"\blangchain\b"],
    "Machine Learning": [r"\bmachine\s+learning\b"],
    "Deep Learning": [r"\bdeep\s+learning\b"],
    "NLP": [r"\bnlp\b", r"\bnatural\s+language\s+processing\b"],
    "Spark": [r"\b(?:apache\s+)?spark\b", r"\bpyspark\b"],
    "Airflow": [r"\bairflow\b"],
    "Kafka": [r"\bkafka\b"],
    "Hadoop": [r"\bhadoop\b"],
    "AWS": [r"\baws\b", r"\bamazon\s+web\s+services\b"],
    "Azure": [r"\bazure\b"],
    "GCP": [r"\bgcp\b", r"\bgoogle\s+cloud\b"],
    "Docker": [r"\bdocker\b"],
    "Kubernetes": [r"\bkubernetes\b", r"\bk8s\b"],
    "Terraform": [r"\bterraform\b"],
    "Linux": [r"\blinux\b"],
    "Git": [r"\bgit\b", r"\bgithub\b", r"\bgitlab\b"],
    "CI/CD": [r"\bci/cd\b", r"\bgithub\s+actions\b", r"\bjenkins\b"],
    "PostgreSQL": [r"\bpostgres(?:ql)?\b"],
    "MySQL": [r"\bmysql\b"],
    "MongoDB": [r"\bmongodb\b"],
    "Redis": [r"\bredis\b"],
    "Snowflake": [r"\bsnowflake\b"],
    "BigQuery": [r"\bbigquery\b"],
    "Databricks": [r"\bdatabricks\b"],
    "Power BI": [r"\bpower\s*bi\b"],
    "Tableau": [r"\btableau\b"],
    "Excel": [r"\bexcel\b"],
    "Cybersecurity": [r"\bcyber\s*security\b", r"\binfosec\b", r"\binformation\s+security\b"],
    "SIEM": [r"\bsiem\b", r"\bsplunk\b", r"\bwazuh\b", r"\bqradar\b"],
    "SOC": [r"\bsoc\b", r"\bsecurity\s+operations\b"],
    "Network Security": [r"\bnetwork\s+security\b", r"\bwireshark\b", r"\bfirewall\b"],
    "Flutter": [r"\bflutter\b"],
    "HTML": [r"\bhtml5?\b"],
    "CSS": [r"\bcss3?\b", r"\btailwind\b"],
}

_FALLBACK_MARKET_SKILLS = [
    {"skill": "SQL", "demand_pct": 50.46},
    {"skill": "Python", "demand_pct": 49.90},
    {"skill": "AWS", "demand_pct": 19.05},
    {"skill": "Azure", "demand_pct": 17.64},
    {"skill": "Tableau", "demand_pct": 15.95},
    {"skill": "Power BI", "demand_pct": 15.10},
    {"skill": "Excel", "demand_pct": 13.60},
    {"skill": "Spark", "demand_pct": 12.21},
    {"skill": "R", "demand_pct": 11.50},
    {"skill": "Docker", "demand_pct": 9.80},
]


def extract_skills_from_text(text: str) -> List[str]:
    """Extract canonical technical skills present in free-form CV or job description text."""
    if not text:
        return []
    found: List[str] = []
    for canonical, patterns in CANONICAL_SKILLS.items():
        if any(re.search(pat, text, re.IGNORECASE) for pat in patterns):
            found.append(canonical)
    return found


def _load_top_market_skills(limit: int = 12) -> List[Dict[str, Any]]:
    if os.path.exists(INSIGHTS_PATH):
        try:
            with open(INSIGHTS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            pct_map = (data.get("skills_analysis") or {}).get("top_skills_pct") or {}
            if pct_map:
                items = [{"skill": k, "demand_pct": v} for k, v in pct_map.items()]
                items.sort(key=lambda x: x["demand_pct"], reverse=True)
                return items[:limit]
        except Exception:
            pass
    return _FALLBACK_MARKET_SKILLS[:limit]


def analyze_job_skill_gap(
    user_skills: List[str],
    job_skills: Optional[List[str]] = None,
    job_context: str = "",
    job_title: str = ""
) -> Dict[str, Any]:
    """Compare candidate skills against a specific job's explicit + extracted skills."""
    user_norm = {s.strip().lower(): s.strip() for s in (user_skills or []) if s and s.strip()}

    required: List[str] = []
    seen_req = set()
    for s in (job_skills or []):
        s_clean = s.strip()
        if s_clean and s_clean.lower() not in seen_req:
            required.append(s_clean)
            seen_req.add(s_clean.lower())

    for extracted in extract_skills_from_text(f"{job_title} {job_context}"):
        if extracted.lower() not in seen_req:
            required.append(extracted)
            seen_req.add(extracted.lower())

    matched: List[str] = []
    missing: List[str] = []
    for req in required:
        req_low = req.lower()
        if req_low in user_norm or any(u in req_low or req_low in u for u in user_norm if len(u) >= 2):
            matched.append(req)
        else:
            missing.append(req)

    total_req = len(required)
    return {
        "matched_skills": matched,
        "missing_skills": missing,
        "match_count": len(matched),
        "total_required": total_req,
        "match_pct": round((len(matched) / total_req) * 100, 1) if total_req else 0.0,
    }


def analyze_market_skill_gap(user_skills: List[str]) -> Dict[str, Any]:
    """Compare candidate skills against top empirically demanded AI/Data market skills."""
    market_skills = _load_top_market_skills(limit=12)
    user_low = {s.strip().lower() for s in (user_skills or []) if s and s.strip()}

    covered = []
    gaps = []
    for item in market_skills:
        skill_name = item["skill"]
        if skill_name.lower() in user_low:
            covered.append(item)
        else:
            gaps.append(item)

    return {
        "dataset_source": "reports/market_insights.json (34,979 postings, 2023)",
        "top_skills_checked": len(market_skills),
        "covered_count": len(covered),
        "covered_skills": covered,
        "missing_high_impact_skills": gaps[:6],
        "readiness_pct": round((len(covered) / max(1, len(market_skills))) * 100, 1),
    }


def parse_resume_text(text: str) -> Dict[str, Any]:
    """Parse CV/resume text into skills, experience years, education level, and market gap."""
    clean = (text or "").strip()
    if len(clean) < 20:
        raise ValueError("Resume text must be at least 20 characters.")

    skills = extract_skills_from_text(clean)

    # Experience extraction
    exp_years = 0.0
    m_exp = re.findall(r'(\d+(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:experience|exp)?', clean, re.IGNORECASE)
    if m_exp:
        vals = [float(x) for x in m_exp if 0 <= float(x) <= 45]
        if vals:
            exp_years = max(vals)

    # Education extraction
    lower = clean.lower()
    education = "Graduate / Professional"
    if any(k in lower for k in ["phd", "doctorate", "ph.d"]):
        education = "PhD"
    elif any(k in lower for k in ["m.sc", "msc", "master", "mba"]):
        education = "Master's Degree"
    elif any(k in lower for k in ["undergraduate", "semester", "final year", "student", "expected 202"]):
        education = "CSE / Tech Student"
    elif any(k in lower for k in ["b.sc", "bsc", "bachelor", "b.tech", "computer science"]):
        education = "B.Sc. in CSE / Engineering"

    return {
        "skills": skills,
        "experience_years": exp_years,
        "education_level": education,
        "market_skill_gap": analyze_market_skill_gap(skills),
    }
