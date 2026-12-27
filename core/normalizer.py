import re
import os
import json
from datetime import datetime, timezone
from typing import Optional, Tuple, List, Dict
from core.models import (
    SalaryInfo, ExperienceRequirement, CompanyTier, 
    WorkplaceType, RemotePolicy, RemoteEligibility, CandidateEligibility,
    ExperienceLevel, EmploymentType
)

# Currency exchange rates relative to USD (1 USD = X Currency)
EXCHANGE_RATES_TO_USD = {
    "USD": 1.0,
    "EUR": 1.08,
    "GBP": 1.28,
    "BDT": 1 / 120.0,   # ~120 BDT per USD
    "INR": 1 / 84.0,    # ~84 INR per USD
    "SGD": 0.76,
    "AED": 0.272,
    "CAD": 0.74,
    "AUD": 0.66,
    "JPY": 0.0067,
    "CHF": 1.14
}

EXCHANGE_RATE_METADATA = {
    "as_of": "2026-10-01",
    "source": "Reference FX table (1 USD = 120 BDT)"
}

COUNTRY_REGIONS = {
    "Bangladesh": "Asia-Pacific",
    "India": "Asia-Pacific",
    "China": "Asia-Pacific",
    "Japan": "Asia-Pacific",
    "South Korea": "Asia-Pacific",
    "Singapore": "Asia-Pacific",
    "Malaysia": "Asia-Pacific",
    "Australia": "Oceania",
    "New Zealand": "Oceania",
    "United States": "North America",
    "Canada": "North America",
    "United Kingdom": "Europe",
    "Germany": "Europe",
    "France": "Europe",
    "Netherlands": "Europe",
    "Ireland": "Europe",
    "Sweden": "Europe",
    "Switzerland": "Europe",
    "United Arab Emirates": "Middle East",
    "Saudi Arabia": "Middle East",
    "Qatar": "Middle East"
}

TOP_MNCS = {
    "unilever", "british american tobacco", "bat", "grameenphone", "gp", 
    "robi", "banglalink", "nestle", "standard chartered", "hsbc", "huawei", 
    "samsung", "chevron", "marico", "reckitt", "ericsson", "novartis", "sanofi",
    "google", "microsoft", "amazon", "apple", "meta", "netflix", "stripe", "uber"
}

TOP_CONGLOMERATES_AND_BANKS = {
    "brac", "brac bank", "bkash", "eastern bank", "ebl", "city bank", 
    "dutch-bangla", "dbbl", "idlc", "ipdc", "pubali bank", "mutual trust bank",
    "square", "square pharmaceuticals", "beximco", "pran", "rfl", "pran-rfl",
    "aci", "akij", "walton", "meghna group", "mgi", "bashundhara", "apex", 
    "dbl", "summit", "ananta", "brain station 23", "enosis", "optimizely", 
    "pathao", "chaldal", "daraz", "icddr,b", "tcs", "infosys", "wipro", "reliance"
}

def convert_to_usd(amount: float, from_curr: str) -> float:
    rate = EXCHANGE_RATES_TO_USD.get(from_curr.upper(), 1.0)
    return round(amount * rate, 2)

def convert_usd_to_bdt(usd_amount: float) -> float:
    return round(usd_amount * 120.0, 2)

def parse_salary(raw_salary: Optional[str], default_currency: str = "BDT") -> SalaryInfo:
    """Parse global multi-currency salary strings into structured canonical SalaryInfo."""
    if not raw_salary:
        return SalaryInfo(disclosed=False, raw_text="Negotiable", salary_type="not_disclosed")

    clean_text = raw_salary.strip()
    lower = clean_text.lower()

    if any(k in lower for k in ["negotiable", "attractive", "company policy", "not disclosed", "confidential", "competitive", "not verified"]):
        return SalaryInfo(disclosed=False, raw_text=clean_text, salary_type="not_disclosed")

    # Detect specific multi-character currency prefixes BEFORE generic '$'
    currency = default_currency
    if "s$" in lower or "sgd" in lower:
        currency = "SGD"
    elif "a$" in lower or "aud" in lower:
        currency = "AUD"
    elif "c$" in lower or "cad" in lower:
        currency = "CAD"
    elif "€" in clean_text or "eur" in lower:
        currency = "EUR"
    elif "£" in clean_text or "gbp" in lower:
        currency = "GBP"
    elif "₹" in clean_text or "inr" in lower or "lpa" in lower or "lakh" in lower or "lac" in lower:
        currency = "INR"
    elif "tk" in lower or "bdt" in lower or "৳" in clean_text:
        currency = "BDT"
    elif "aed" in lower:
        currency = "AED"
    elif "chf" in lower:
        currency = "CHF"
    elif "¥" in clean_text or "jpy" in lower:
        currency = "JPY"
    elif "$" in clean_text or "usd" in lower:
        currency = "USD"

    # 1. Handle "k" notation e.g. "$120k - $150k" or "$5k/mo"
    k_pattern = re.findall(r'(\d+(?:\.\d+)?)\s*k\b', lower)
    if k_pattern:
        numbers = [float(n) * 1000 for n in k_pattern]
    # 2. Handle Indian Lakhs / LPA ranges e.g. "12 - 18 LPA" or "12-18 Lakhs"
    elif re.search(r'(?:lpa|lakh|lac)\b', lower):
        lakh_nums = re.findall(r'\d+(?:\.\d+)?', lower)
        numbers = [float(n) * 100000 for n in lakh_nums if 0.5 <= float(n) <= 500]
        currency = "INR"
    else:
        # Strip calendar years (e.g. "Salary 2026 budget 50000") unless directly attached to currency
        scrubbed = re.sub(
            r'(?<![$€£₹৳])(?<!usd\s)(?<!eur\s)(?<!gbp\s)(?<!bdt\s)(?<!tk\.\s)(?<!tk\s)\b(?:19\d{2}|20[0-3]\d)\b',
            ' ',
            clean_text,
            flags=re.IGNORECASE
        )
        normalized = scrubbed.replace(",", "")
        is_hourly_or_daily = any(k in lower for k in ["/hr", "per hour", "hourly", "/day", "per day", "daily"])
        num_pattern = r'\b\d{1,8}(?:\.\d+)?\b' if is_hourly_or_daily else r'\b\d{3,8}(?:\.\d+)?\b'
        numbers = [float(n) for n in re.findall(num_pattern, normalized)]

    if not numbers:
        return SalaryInfo(disclosed=False, raw_text=clean_text, salary_type="not_disclosed")

    if len(numbers) >= 2:
        min_sal = min(numbers[0], numbers[1])
        max_sal = max(numbers[0], numbers[1])
    else:
        min_sal = numbers[0]
        max_sal = numbers[0]

    # Determine pay period explicitly first, then heuristic fallback
    if any(k in lower for k in ["/hr", "per hour", "hourly"]):
        period = "Hourly"
    elif any(k in lower for k in ["/day", "per day", "daily"]):
        period = "Daily"
    elif any(k in lower for k in ["/mo", "per month", "monthly", "month", "p.m"]):
        period = "Monthly"
    elif any(k in lower for k in ["/yr", "per year", "annual", "year", "annum", "lpa", "p.a"]):
        period = "Annual"
    elif currency in ["USD", "EUR", "GBP", "CAD", "AUD", "SGD", "CHF"]:
        period = "Annual" if min_sal >= 20000 else "Monthly"
    elif currency == "INR":
        period = "Annual" if min_sal >= 200000 else "Monthly"
    else:
        period = "Monthly"

    # Canonical annualization across ALL currencies
    if period == "Monthly":
        annual_min = min_sal * 12.0
        annual_max = max_sal * 12.0
    elif period == "Hourly":
        annual_min = min_sal * 2080.0
        annual_max = max_sal * 2080.0
    elif period == "Daily":
        annual_min = min_sal * 260.0
        annual_max = max_sal * 260.0
    else:
        annual_min = min_sal
        annual_max = max_sal

    usd_min = convert_to_usd(annual_min, currency)
    usd_max = convert_to_usd(annual_max, currency)
    bdt_min = convert_usd_to_bdt(usd_min)
    bdt_max = convert_usd_to_bdt(usd_max)

    return SalaryInfo(
        disclosed=True,
        min_salary=min_sal,
        max_salary=max_sal,
        currency=currency,
        period=period,
        raw_text=clean_text,
        salary_type="employer_provided",
        salary_usd_min=usd_min,
        salary_usd_max=usd_max,
        salary_bdt_min=bdt_min,
        salary_bdt_max=bdt_max
    )

def parse_experience(raw_exp: Optional[str]) -> ExperienceRequirement:
    """Parse experience text like '4 to 8 years' or 'At least 2 year(s)'."""
    if not raw_exp:
        return ExperienceRequirement(min_years=None, max_years=None, raw_text="")

    clean = raw_exp.strip()
    lower = clean.lower()

    if "fresher" in lower or "entry" in lower or "graduate" in lower:
        return ExperienceRequirement(min_years=0.0, max_years=1.0, raw_text=clean)
    if "intern" in lower:
        return ExperienceRequirement(min_years=0.0, max_years=1.0, raw_text=clean)

    numbers = [float(n) for n in re.findall(r'\b\d+(?:\.\d+)?\b', clean)]
    if not numbers:
        return ExperienceRequirement(min_years=None, max_years=None, raw_text=clean)

    if len(numbers) >= 2 and ("to" in lower or "-" in lower):
        min_y = min(numbers[0], numbers[1])
        max_y = max(numbers[0], numbers[1])
    elif "at least" in lower or "+" in lower or "minimum" in lower:
        min_y = numbers[0]
        max_y = None
    elif "at most" in lower or "maximum" in lower:
        min_y = 0.0
        max_y = numbers[0]
    else:
        min_y = numbers[0]
        max_y = numbers[0]

    return ExperienceRequirement(min_years=min_y, max_years=max_y, raw_text=clean)

def classify_experience_level(
    exp: ExperienceRequirement,
    title: str = "",
    context: str = ""
) -> ExperienceLevel:
    """Categorize experience requirement into career level using title, explicit years, and context cues."""
    raw = (exp.raw_text or "").lower().strip()
    title_low = (title or "").lower()
    ctx_low = (context or "").lower()
    combined_title = f"{raw} {title_low}"

    # 1. Explicit title / raw_text level markers (highest priority: Senior/Exec/Manager before numeric defaults)
    if re.search(r'\b(intern|internship|trainee|apprentice|co-op)\b', combined_title):
        return "Internship"
    if re.search(r'\b(vp|vice president|chief|cto|ceo|cfo|ciso|head of|director)\b', title_low):
        return "Executive"
    if re.search(r'\b(principal|staff|architect|lead|distinguished)\b', combined_title):
        return "Lead / Principal"
    if re.search(r'\b(senior|sr\.?|iii|manager)\b', combined_title):
        return "Senior"
    if re.search(r'\b(junior|jr\.?|associate)\b', combined_title):
        return "Junior"
    if re.search(r'\b(fresher|entry[\s\-]?level|new\s+grad|graduate\s+(?:engineer|developer|analyst|program))\b', combined_title):
        return "Entry Level"
    if re.search(r'\b(mid[\s\-]?level|intermediate|ii)\b', combined_title):
        return "Mid Level"

    # 2. Numeric years from explicit parsed experience (ignore unpopulated None or blank raw_text)
    has_numeric_exp = bool(raw and re.search(r'\d', raw) and exp.min_years is not None)
    if has_numeric_exp:
        min_y = exp.min_years or 0.0
        if min_y < 1.0:
            return "Entry Level"
        elif min_y <= 2.0:
            return "Junior"
        elif min_y <= 5.0:
            return "Mid Level"
        elif min_y <= 9.0:
            return "Senior"
        else:
            return "Lead / Principal"

    # 3. Extract explicit years from description/context when raw experience wasn't supplied
    m_ctx = re.search(r'\b(\d{1,2})\s*\+?\s*(?:to\s*\d{1,2}\s*)?years?\s+(?:of\s+)?(?:experience|exp)\b', ctx_low[:800])
    if m_ctx:
        yrs = int(m_ctx.group(1))
        if yrs < 1:
            return "Entry Level"
        elif yrs <= 2:
            return "Junior"
        elif yrs <= 5:
            return "Mid Level"
        elif yrs <= 9:
            return "Senior"
        return "Lead / Principal"

    if re.search(r'\b(mid[\s\-]?level|intermediate)\b', ctx_low[:400]):
        return "Mid Level"

    return "Unknown"

def normalize_location(location_str: Optional[str]) -> Tuple[str, str, str]:
    """Extract (city, country, region) from location string."""
    if not location_str:
        return "Worldwide", "Worldwide", "Worldwide"
        
    loc = location_str.strip()
    lower = loc.lower()
    
    country_mappings = [
        # Bangladesh
        ("bangladesh", "Bangladesh"), ("dhaka", "Bangladesh"), ("chittagong", "Bangladesh"), 
        ("sylhet", "Bangladesh"), ("khulna", "Bangladesh"), ("rajshahi", "Bangladesh"),
        # India
        ("india", "India"), ("bangalore", "India"), ("bengaluru", "India"), ("delhi", "India"), 
        ("mumbai", "India"), ("hyderabad", "India"), ("pune", "India"), ("chennai", "India"), 
        ("noida", "India"), ("gurgaon", "India"),
        # United States
        ("united states", "United States"), ("usa", "United States"), ("u.s.a.", "United States"), 
        ("u.s.", "United States"), (r"\bus\b", "United States"), ("new york", "United States"), 
        ("san francisco", "United States"), ("seattle", "United States"), ("austin", "United States"), 
        ("california", "United States"), ("chicago", "United States"), ("boston", "United States"), 
        ("los angeles", "United States"),
        # United Kingdom
        ("united kingdom", "United Kingdom"), ("uk", "United Kingdom"), ("london", "United Kingdom"), 
        ("manchester", "United Kingdom"), ("edinburgh", "United Kingdom"), ("birmingham", "United Kingdom"),
        # Germany
        ("germany", "Germany"), ("deutschland", "Germany"), ("berlin", "Germany"), ("munich", "Germany"), 
        ("münchen", "Germany"), ("frankfurt", "Germany"), ("hamburg", "Germany"), ("cologne", "Germany"), 
        ("köln", "Germany"), ("stuttgart", "Germany"), ("düsseldorf", "Germany"), ("karlsruhe", "Germany"),
        # Singapore
        ("singapore", "Singapore"),
        # Japan
        ("japan", "Japan"), ("tokyo", "Japan"), ("osaka", "Japan"),
        # Canada
        ("canada", "Canada"), ("toronto", "Canada"), ("vancouver", "Canada"), ("montreal", "Canada"), ("ottawa", "Canada"),
        # Australia
        ("australia", "Australia"), ("sydney", "Australia"), ("melbourne", "Australia"), ("brisbane", "Australia"),
        # UAE
        ("united arab emirates", "United Arab Emirates"), ("uae", "United Arab Emirates"), ("dubai", "United Arab Emirates"), ("abu dhabi", "United Arab Emirates"),
        # China
        ("china", "China"), ("beijing", "China"), ("shanghai", "China"), ("shenzhen", "China"),
        # Netherlands
        ("netherlands", "Netherlands"), ("amsterdam", "Netherlands"), ("rotterdam", "Netherlands"),
        # Ireland
        ("ireland", "Ireland"), ("dublin", "Ireland"),
        # France
        ("france", "France"), ("paris", "France"), ("lyon", "France"),
        # Sweden
        ("sweden", "Sweden"), ("stockholm", "Sweden"), ("gothenburg", "Sweden"),
        # Switzerland
        ("switzerland", "Switzerland"), ("zurich", "Switzerland"), ("geneva", "Switzerland"),
        # Qatar
        ("qatar", "Qatar"), ("doha", "Qatar"),
        # Saudi Arabia
        ("saudi arabia", "Saudi Arabia"), ("riyadh", "Saudi Arabia"), ("jeddah", "Saudi Arabia"),
        # Other European
        ("poland", "Poland"), ("warsaw", "Poland"), ("spain", "Spain"), ("madrid", "Spain"), 
        ("barcelona", "Spain"), ("italy", "Italy"), ("rome", "Italy"), ("milan", "Italy"),
        # Worldwide / Remote
        ("worldwide", "Worldwide"), ("remote", "Worldwide"), ("anywhere", "Worldwide"), ("global", "Worldwide")
    ]
    
    detected_country = "Worldwide"
    for pattern, c_name in country_mappings:
        if pattern.startswith(r"\b"):
            if re.search(pattern, lower):
                detected_country = c_name
                break
        elif re.search(r'\b' + re.escape(pattern) + r'\b', lower):
            detected_country = c_name
            break
            
    region = COUNTRY_REGIONS.get(detected_country, "Worldwide")
    city = loc.split(",")[0].strip() if "," in loc else loc
    return city, detected_country, region

def classify_remote_policy(title: str, location: str, context: str = "") -> Tuple[WorkplaceType, RemoteEligibility]:
    """Intelligently classify workplace mode and candidate remote eligibility with explicit evidence."""
    combined = f"{title} {location} {context}".lower()

    # 1. Check for explicit Worldwide / Anywhere Remote
    worldwide_phrases = [
        "worldwide remote", "remote - worldwide", "remote (worldwide)", "work from anywhere",
        "remote: anywhere", "anywhere in the world", "global remote",
        "remote worldwide", "100% remote (worldwide)", "remote from anywhere"
    ]
    matched_worldwide = next((p for p in worldwide_phrases if p in combined), None)
    is_worldwide = matched_worldwide is not None

    # 2. Check for Country-Restricted Remote / Local residency requirements
    country_restriction_patterns = [
        ("United States", [
            "remote - us only", "us only", "usa only", "united states only",
            "remote (us)", "remote (usa)", "within the us", "within united states",
            "based in the us", "based in united states", "us residents"
        ]),
        ("India", ["remote - india only", "remote (india)", "india only", "within india", "based in india"]),
        ("United Kingdom", ["remote - uk only", "uk only", "remote (uk)", "within uk", "within united kingdom", "based in the uk"]),
        ("Germany", ["remote - germany only", "germany only", "remote (germany)", "remote within germany", "within germany", "based in germany"]),
        ("Canada", ["remote - canada only", "canada only", "remote (canada)", "within canada", "based in canada"]),
        ("Australia", ["remote - australia only", "australia only", "within australia", "based in australia"]),
        ("Singapore", ["remote - singapore only", "singapore only", "within singapore", "based in singapore"]),
        ("Bangladesh", ["bangladesh only", "within bangladesh"])
    ]
    restricted_countries: List[str] = []
    evidence_notes: List[str] = []
    for cname, patterns in country_restriction_patterns:
        hit = next((p for p in patterns if p in combined), None)
        if hit:
            restricted_countries.append(cname)
            evidence_notes.append(f"Restricted to {cname} ('{hit}')")

    # 3. Check for Regional Remote
    restricted_regions: List[str] = []
    if any(p in combined for p in ["apac", "asia-pacific", "remote - asia"]):
        restricted_regions.append("Asia-Pacific")
        evidence_notes.append("Regional scope: Asia-Pacific")
    if any(p in combined for p in ["emea", "remote - europe", "europe only", "within europe", "eu only"]):
        restricted_regions.append("Europe")
        evidence_notes.append("Regional scope: Europe")
    if any(p in combined for p in ["americas", "latam", "north america only"]):
        restricted_regions.append("Americas")
        evidence_notes.append("Regional scope: Americas")

    # 4. Visa Sponsorship & International applicants
    visa_sponsorship = any(v in combined for v in [
        "visa sponsorship", "visa sponsored", "sponsorship available", "relocation assistance",
        "visa support", "willing to sponsor"
    ])
    work_auth_required = any(w in combined for w in [
        "must be authorized to work", "no sponsorship", "valid work authorization", "citizens only"
    ])

    # 5. Workplace Type & Policy (never default ambiguous "remote" or "hybrid" to Worldwide)
    is_hybrid = "hybrid" in combined
    is_remote = is_worldwide or bool(restricted_countries) or bool(restricted_regions) or ("remote" in combined)

    if is_hybrid:
        workplace_type: WorkplaceType = "Hybrid"
        if restricted_countries:
            policy: RemotePolicy = "Country-Restricted"
        elif restricted_regions:
            policy = "Regional"
        else:
            policy = "Country-Restricted"
            evidence_notes.append("Hybrid arrangement — requires local commuting presence")
    elif is_remote:
        workplace_type = "Remote"
        if restricted_countries:
            policy = "Country-Restricted"
        elif is_worldwide:
            policy = "Worldwide"
            evidence_notes.append(f"Explicit worldwide remote phrasing ('{matched_worldwide}')")
        elif restricted_regions:
            policy = "Regional"
        else:
            policy = "Country-Restricted"
            evidence_notes.append("Remote mentioned without explicit worldwide scope — check listing")
    else:
        workplace_type = "On-site"
        policy = "Not Remote"
        if visa_sponsorship:
            evidence_notes.append("On-site with visa sponsorship mentioned")
        else:
            evidence_notes.append("On-site position")

    accepts_international = (policy == "Worldwide") or visa_sponsorship or ("international applicants" in combined)

    eligibility = RemoteEligibility(
        policy=policy,
        allowed_countries=restricted_countries,
        allowed_regions=restricted_regions,
        timezone_requirements="Any" if policy == "Worldwide" else None,
        accepts_international=accepts_international,
        requires_work_authorization=work_auth_required,
        visa_sponsorship=visa_sponsorship,
        relocation_assistance="relocation" in combined,
        remote_evidence="; ".join(evidence_notes) if evidence_notes else None
    )

    return workplace_type, eligibility


def evaluate_candidate_eligibility(
    job_country: str,
    workplace_type: WorkplaceType,
    remote_eligibility: RemoteEligibility,
    candidate_origin_country: str = "Bangladesh"
) -> CandidateEligibility:
    """Evaluate honestly whether an applicant from candidate_origin_country can apply."""
    origin = candidate_origin_country.strip().title()
    origin_region = COUNTRY_REGIONS.get(origin, "Asia-Pacific")

    # On-site / Hybrid in same country
    if workplace_type in ["On-site", "Hybrid"] and job_country.lower() == origin.lower():
        return CandidateEligibility(
            is_eligible=True,
            status="eligible",
            reason=f"Local {workplace_type.lower()} position in {job_country}."
        )

    # Explicit Country-Restricted remote (checked BEFORE generic worldwide/international)
    if remote_eligibility.allowed_countries:
        allowed = [c.lower() for c in remote_eligibility.allowed_countries]
        if origin.lower() in allowed:
            return CandidateEligibility(
                is_eligible=True,
                status="eligible",
                reason=f"Remote position authorized for residents of {origin}."
            )
        country_str = ", ".join(remote_eligibility.allowed_countries)
        return CandidateEligibility(
            is_eligible=False,
            status="ineligible",
            reason=f"Restricted to applicants residing in {country_str}. Applicants from {origin} are not eligible."
        )

    # Explicit Remote Worldwide
    if workplace_type == "Remote" and (remote_eligibility.policy == "Worldwide" or remote_eligibility.accepts_international):
        return CandidateEligibility(
            is_eligible=True,
            status="eligible",
            reason=f"Worldwide remote opportunity. Applicants from {origin} are eligible."
        )

    # Regional Remote
    if remote_eligibility.allowed_regions:
        if origin_region in remote_eligibility.allowed_regions:
            return CandidateEligibility(
                is_eligible=True,
                status="eligible",
                reason=f"Regional remote ({', '.join(remote_eligibility.allowed_regions)}) — covers {origin}."
            )
        region_str = ", ".join(remote_eligibility.allowed_regions)
        return CandidateEligibility(
            is_eligible=False,
            status="ineligible",
            reason=f"Restricted to {region_str} timezone/region. {origin} is outside this region."
        )

    # Remote with unverified / country-restricted scope
    if workplace_type == "Remote":
        if job_country.lower() == origin.lower():
            return CandidateEligibility(
                is_eligible=True,
                status="eligible",
                reason=f"Remote role in {origin}."
            )
        scope_note = f" (listed in {job_country})" if job_country and job_country != "Worldwide" else ""
        return CandidateEligibility(
            is_eligible=False,
            status="conditional",
            reason=f"Remote policy not explicitly stated as worldwide{scope_note} — check listing for residency requirements."
        )

    # On-site abroad with Visa Sponsorship
    if job_country.lower() != origin.lower() and remote_eligibility.visa_sponsorship:
        return CandidateEligibility(
            is_eligible=True,
            status="eligible",
            reason=f"International position in {job_country} with Visa Sponsorship available."
        )

    # On-site / Hybrid abroad without sponsorship
    if job_country.lower() != origin.lower():
        return CandidateEligibility(
            is_eligible=False,
            status="conditional",
            reason=f"Located in {job_country}. Requires existing work authorization or permanent residency."
        )

    return CandidateEligibility(
        is_eligible=True,
        status="eligible",
        reason="General opportunity — open to qualified candidates."
    )

def parse_date(date_str: Optional[str]) -> Optional[datetime]:
    """Parse various ISO and textual date formats."""
    if not date_str:
        return None
    date_str = date_str.strip()
    
    for fmt in [
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%b %d, %Y",
        "%d %b %Y"
    ]:
        try:
            return datetime.strptime(date_str, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
            
    m = re.search(r'([A-Za-z]{3})\s+(\d{1,2}),\s+(\d{4})', date_str)
    if m:
        try:
            month_str, day_str, year_str = m.groups()
            return datetime.strptime(f"{month_str} {day_str} {year_str}", "%b %d %Y").replace(tzinfo=timezone.utc)
        except Exception:
            pass

COMPANIES_JSON_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "companies.json")
CURATED_COMPANY_TIERS = {}
if os.path.exists(COMPANIES_JSON_PATH):
    try:
        with open(COMPANIES_JSON_PATH, "r", encoding="utf-8") as f:
            for item in json.load(f):
                CURATED_COMPANY_TIERS[item["name"].lower().strip()] = item["tier"]
    except Exception:
        pass

def classify_company_tier(company_name: str) -> CompanyTier:
    """Classify corporate standing based on company name."""
    lower = company_name.lower().strip()
    
    if lower in CURATED_COMPANY_TIERS:
        return CURATED_COMPANY_TIERS[lower]
        
    if any(c in lower for c in ["leading", "reputed", "confidential", "multinational company", "group of companies"]) and len(lower.split()) <= 5:
        if not any(top in lower for top in TOP_CONGLOMERATES_AND_BANKS):
            return "Confidential"
            
    for mnc in TOP_MNCS:
        if mnc in lower:
            return "MNC"
            
    for cong in TOP_CONGLOMERATES_AND_BANKS:
        if cong in lower:
            if "bank" in lower or "financial" in lower or "ipdc" in lower or "idlc" in lower:
                return "Financial Institution"
            return "Conglomerate"
            
    if any(k in lower for k in ["ltd", "limited", "plc", "corp", "group", "holdings", "inc", "gmbh", "technologies"]):
        return "Corporate"
        
    return "SME"

def clean_html(raw_html: str) -> str:
    """Remove HTML tags and entities from job context."""
    if not raw_html:
        return ""
    text = re.sub(r'<[^>]+>', ' ', raw_html)
    text = text.replace("&amp;", "&").replace("&nbsp;", " ").replace("&quot;", '"').replace("&#39;", "'")
    return re.sub(r'\s+', ' ', text).strip()
