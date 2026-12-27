"""
Controlled Synonym & Occupation Taxonomy
Provides deliberate, curated semantic expansions for tech, engineering, and data professions.
Expands queries into high-precision equivalents without unbounded noise.
"""

from typing import List, Dict, Set
import re

OCCUPATION_SYNONYMS: Dict[str, List[str]] = {
    "cybersecurity analyst": [
        "cybersecurity analyst",
        "cyber security analyst",
        "information security analyst",
        "security analyst",
        "soc analyst",
        "cyber defense analyst",
        "security operations analyst",
        "infosec analyst",
        "security engineer",
        "threat intelligence analyst"
    ],
    "c++ developer": [
        "c++ developer",
        "c++ software engineer",
        "c++ software developer",
        "c++ engineer",
        "c++ backend engineer",
        "c++ systems engineer",
        "embedded c++",
        "c/c++ developer",
        "c/c++ software engineer",
        "systems engineer c++"
    ],
    "java developer": [
        "java developer",
        "java software engineer",
        "java backend engineer",
        "java engineer",
        "senior java developer",
        "core java developer",
        "spring boot developer",
        "java/spring developer"
    ],
    "software engineer": [
        "software engineer",
        "software developer",
        "full stack engineer",
        "full stack developer",
        "backend engineer",
        "frontend engineer",
        "systems software engineer",
        "swe"
    ],
    "machine learning engineer": [
        "machine learning engineer",
        "ml engineer",
        "machine learning scientist",
        "ai/ml engineer",
        "deep learning engineer",
        "applied machine learning engineer",
        "mle"
    ],
    "data analyst": [
        "data analyst",
        "business intelligence analyst",
        "bi analyst",
        "analytics engineer",
        "product analyst",
        "data visualization analyst",
        "quantitative analyst"
    ],
    "frontend developer": [
        "frontend developer",
        "front end developer",
        "frontend engineer",
        "front end engineer",
        "ui engineer",
        "react developer",
        "react engineer",
        "web developer"
    ],
    "backend developer": [
        "backend developer",
        "back end developer",
        "backend engineer",
        "back end engineer",
        "api engineer",
        "server engineer",
        "cloud backend engineer"
    ],
    "ai engineer": [
        "ai engineer",
        "artificial intelligence engineer",
        "generative ai engineer",
        "ai research engineer",
        "llm engineer",
        "ai application engineer"
    ],
    "internship": [
        "internship",
        "intern",
        "software engineer intern",
        "engineering intern",
        "summer intern",
        "graduate intern",
        "trainee",
        "co-op"
    ],
    "data engineer": [
        "data engineer",
        "big data engineer",
        "data platform engineer",
        "etl developer",
        "pipeline engineer",
        "analytics engineer"
    ],
    "devops engineer": [
        "devops engineer",
        "site reliability engineer",
        "sre",
        "cloud infrastructure engineer",
        "platform engineer",
        "cloud engineer",
        "infrastructure engineer"
    ],
    "product manager": [
        "product manager",
        "technical product manager",
        "associate product manager",
        "group product manager",
        "pm"
    ],
    "qa engineer": [
        "qa engineer",
        "quality assurance engineer",
        "sdet",
        "software test engineer",
        "automation test engineer",
        "test automation engineer"
    ]
}

KEYWORD_ALIASES: Dict[str, List[str]] = {
    "intern": ["intern", "internship", "trainee", "co-op"],
    "c++": ["c++", "cpp"],
    "c#": ["c#", "csharp"],
    "ml": ["ml", "machine learning"],
    "ai": ["ai", "artificial intelligence"],
    "js": ["js", "javascript"],
    "ts": ["ts", "typescript"],
    "k8s": ["k8s", "kubernetes"],
}

def normalize_search_query(query: str) -> List[str]:
    """
    Expands query using deliberate occupation taxonomy when a full occupation phrase matches,
    without letting short generic tokens like 'developer' or 'java' hijack unrelated phrases.
    """
    if not query:
        return []

    clean_q = re.sub(r"[^\w\s\+\#/-]", " ", query).strip().lower()
    clean_q = re.sub(r"\s+", " ", clean_q)
    if not clean_q:
        return []

    # Exact alias for short keywords
    if clean_q in KEYWORD_ALIASES:
        return list(KEYWORD_ALIASES[clean_q])

    # Exact key match or full occupation phrase match (never match clean_q as a bare substring of a longer key)
    for key, synonyms in OCCUPATION_SYNONYMS.items():
        if clean_q == key or key in clean_q:
            out = [clean_q]
            for s in synonyms:
                s_clean = s.strip()
                if s_clean and s_clean not in out:
                    out.append(s_clean)
            return out

    # Phrase token match (e.g. "senior c++ developer" contains all tokens of "c++ developer")
    q_tokens = set(clean_q.split())
    for key, synonyms in OCCUPATION_SYNONYMS.items():
        key_tokens = set(key.split())
        if len(key_tokens) >= 2 and key_tokens.issubset(q_tokens):
            out = [clean_q]
            for s in synonyms:
                s_clean = s.strip()
                if s_clean and s_clean not in out:
                    out.append(s_clean)
            return out

    return [clean_q]
