"""
Filtering logic for job postings.

Enforces:
1. Max experience limit (default <= 3 years experience, excluding jobs requiring > 3 years)
2. Strict tech roles (excluding sales, marketing, HR, finance, non-tech)
3. Hardware exclusion (excluding ASIC, VLSI, FPGA, chip, board, semiconductor roles)
4. Senior & management exclusion (excluding senior, staff, principal, lead, architect, manager, director)
"""

import json
import re
from pathlib import Path

_CONFIG_PATH = Path(__file__).parent.parent / "config" / "filters.json"
_CFG = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))

_YEAR_RANGE_RE = re.compile(
    r"(\d+)\s*(?:-|to|–)\s*(\d+)\s*\+?\s*(?:yr|yrs|year|years)\b", re.IGNORECASE
)
_YEAR_PLUS_RE = re.compile(r"(\d+)\s*\+\s*(?:yr|yrs|year|years)\b", re.IGNORECASE)
_YEAR_MIN_WORD_RE = re.compile(
    r"(?:minimum|min\.?|at least)\s*(\d+)\s*(?:yr|yrs|year|years)\b", re.IGNORECASE
)
_YEAR_SINGLE_RE = re.compile(r"(\d+)\s*(?:yr|yrs|year|years)\b", re.IGNORECASE)

SENIOR_LEVEL_PATTERNS = [
    re.compile(r"\b(?:level\s*[3-9]|band\s*[3-9]|grade\s*[3-9]|l[4-9]|ic[4-9]|e[4-9])\b", re.IGNORECASE),
    re.compile(r"\b(?:engineer|engr|developer|scientist|specialist)\s+(?:iii|iv|v|vi|3|4|5)\b", re.IGNORECASE)
]

DEV_ROLE_PATTERNS = [
    re.compile(
        r"\b(?:software engineer|software developer|swe|sde|web developer|full stack|frontend|backend|data engineer|"
        r"data scientist|data analyst|analytics engineer|business intelligence|bi developer|bi engineer|ml engineer|"
        r"machine learning engineer|ai engineer|devops|sre|qa engineer|test automation|sdet|developer|programmer)\b",
        re.IGNORECASE
    )
]


def parse_min_years(text: str):
    """Return the minimum years-of-experience implied by text, or None if
    no explicit number could be found."""
    if not text:
        return None

    t = text.replace("_", " ")
    m = _YEAR_RANGE_RE.search(t)
    if m:
        return int(m.group(1))

    m = _YEAR_PLUS_RE.search(t)
    if m:
        return int(m.group(1))

    m = _YEAR_MIN_WORD_RE.search(t)
    if m:
        return int(m.group(1))

    if re.search(r"\bno (?:prior )?experience\b", t, re.IGNORECASE):
        return 0

    m = _YEAR_SINGLE_RE.search(t)
    if m:
        return int(m.group(1))

    return None


_EXP_YEARS_RE = re.compile(
    r"(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?(?:yrs?|years?)\b", re.IGNORECASE
)
_EXP_CONTEXT_RE = re.compile(r"experience|exp\b|minimum|at least|relevant|professional|industry|work", re.IGNORECASE)


def required_years(text: str):
    """Minimum years of experience a *full job description* asks for, or None.

    Unlike parse_min_years (used on titles/short snippets), this only accepts a
    "N years" mention that sits next to experience-related wording, so phrases
    like "a 25 year history" or "a 4 year degree" don't count. The first such
    mention wins: descriptions lead with the primary requirement
    (e.g. "BS + 8 years, or MS + 6 years, or PhD + 3 years" -> 8).
    """
    if not text:
        return None
    t = text.replace("\xa0", " ")
    for m in _EXP_YEARS_RE.finditer(t):
        years = int(m.group(1))
        if years > 25:
            continue
        window = t[max(0, m.start() - 60): m.end() + 60]
        if re.search(r"degree|bachelor|master|course|program|programme|warranty|history|old\b", t[m.end(): m.end() + 25], re.IGNORECASE):
            continue
        if _EXP_CONTEXT_RE.search(window):
            return years
    if re.search(r"\b(?:no (?:prior )?experience (?:is )?required|freshers? (?:are )?(?:welcome|eligible))\b", t, re.IGNORECASE):
        return 0
    return None


def _contains_any(text: str, words) -> bool:
    """Matches words using word boundaries to prevent substring collisions."""
    t = text.replace("_", " ").lower()
    for w in words:
        w_clean = w.lower().strip()
        if not w_clean:
            continue
        pattern = r"\b" + re.escape(w_clean) + r"\b"
        if re.search(pattern, t):
            return True
    return False


def is_hardware_role(title: str, department: str = "", description: str = "", url: str = "") -> bool:
    """Detects hardware, semiconductor, silicon, VLSI, ASIC, FPGA, and physical engineering roles."""
    if not _CFG.get("exclude_hardware", True):
        return False

    url_clean = url.replace("-", " ").replace("_", " ").replace("/", " ") if url else ""
    combined = f"{title} {department} {description} {url_clean}"
    hw_words = _CFG.get("hardware_keywords", [])
    return _contains_any(combined, hw_words)


MANAGEMENT_PATTERNS = [
    re.compile(r"\b(?:product|project|program|construction|operations|general|business|account)\s+management\b", re.IGNORECASE),
    re.compile(r"\b(?:product|project|program|operations|general)\s+manager\b", re.IGNORECASE),
    re.compile(r"\bmanagement\s+intern(?:ship)?\b", re.IGNORECASE),
]


def is_management_role(title: str, department: str = "") -> bool:
    """Detects management roles (product management, project management, program management, etc.)."""
    t = f"{title} {department}".replace("_", " ")
    return any(pat.search(t) for pat in MANAGEMENT_PATTERNS)


def is_senior_or_management(title: str, structured_level: str = None, url: str = "") -> bool:
    """Detects senior, lead, staff, principal, architect, or management roles."""
    if not _CFG.get("exclude_senior_management", True):
        return False

    t_norm = title.replace("_", " ")
    if structured_level:
        # SmartRecruiters/LinkedIn-style "Mid-Senior Level" is the default label
        # many companies put on *every* experienced role (including 0-3y ones),
        # so treat it as neutral and let the title / years decide.
        lvl = structured_level.lower().replace("mid-senior", "mid")
        if any(k in lvl for k in ["senior", "lead", "staff", "principal", "manager", "director", "executive"]):
            return True

    senior_words = _CFG.get("senior_management_keywords", [])
    if _contains_any(t_norm, senior_words):
        return True

    if any(pat.search(t_norm) for pat in SENIOR_LEVEL_PATTERNS):
        return True

    if url:
        slug = url.split("?")[0].split("#")[0].split("/")[-1].replace("-", " ").replace("_", " ")
        if _contains_any(slug, senior_words):
            return True

    return False


def is_tech_role(title: str, department: str = "") -> bool:
    """Tech vs non-tech classification."""
    if not _CFG.get("require_tech_role", True):
        return True

    combined = f"{title} {department}"
    t_norm = title.replace("_", " ")

    # Check non-tech keywords first
    non_tech_words = _CFG.get("non_tech_exclude_keywords", [])
    if _contains_any(combined, non_tech_words):
        if not any(pat.search(t_norm) for pat in DEV_ROLE_PATTERNS):
            return False

    tech_words = _CFG.get("tech_department_keywords", [])
    if _contains_any(combined, tech_words) or any(pat.search(t_norm) for pat in DEV_ROLE_PATTERNS):
        return True

    return False


def is_entry_level_or_internship(title: str, description: str = "", structured_level: str = None) -> bool:
    """Decide whether a posting is an internship / fresher / early career role (only checked if require_entry_level is True)."""
    if not _CFG.get("require_entry_level", False):
        return True

    combined = f"{title} {description}"
    if structured_level:
        lvl = structured_level.lower()
        if any(k in lvl for k in ["intern", "apprentice", "entry", "<1", "new grad", "trainee", "graduate"]):
            return True

    min_years = parse_min_years(combined)
    if min_years is not None:
        return min_years <= _CFG.get("max_years_experience_allowed", 3)

    if _contains_any(combined, _CFG.get("entry_level_signals", [])):
        return True

    return False


RESEARCH_KEYWORDS = [
    "research", "researcher", "post doc", "postdoctoral", "research scientist", "applied sciences",
    "research sciences", "applied scientist", "ai scientist", "ai lab", "computer vision", "machine learning",
    "deep learning", "nlp", "generative ai", "genai", "llm", "research fellow", "fellowship"
]


def is_research_role(title: str, department: str = "") -> bool:
    """Checks if a role is an academic, lab, or applied research role."""
    t = f"{title} {department}".replace("_", " ").lower()
    return any(re.search(r"\b" + re.escape(w) + r"\b", t) for w in RESEARCH_KEYWORDS)


def is_strictly_non_tech(title: str, department: str = "") -> bool:
    """Checks if a role belongs strictly to a non-tech corporate division (HR, Sales, Finance, Legal, etc.)."""
    t = f"{title} {department}".replace("_", " ").lower()
    non_tech_words = _CFG.get("non_tech_exclude_keywords", [])
    for w in non_tech_words:
        if re.search(r"\b" + re.escape(w) + r"\b", t):
            if not any(k in t for k in ["software", "data", "ai", "research", "developer", "engineer", "machine learning", "vision", "sciences", "computing"]):
                return True
    return False


def _norm_title(title: str) -> str:
    # "2027 Campus Hire_Engineer_SW" / "Intern-SAP" -> spaced words for matching
    return re.sub(r"[_/|–—]+", " ", title or "").replace(" - ", " ").strip()


# "management" that is a technical discipline rather than managing people/products.
_TECH_MANAGEMENT_RE = re.compile(
    r"\b(?:data|master data|identity|access|iam|configuration|database|test|release|incident|vulnerability|patch|"
    r"asset|network|systems?|cloud|api|device|endpoint|log|secrets?|key|information|knowledge|memory|power|"
    r"storage|cache|state|package|build|content|document|digital asset|exposure|threat|event)\s+(?:&\s+\w+\s+)?management\b",
    re.IGNORECASE,
)


def is_management_title(title: str) -> bool:
    """People / product / project / business management roles - excluded for
    everyone, interns included ("Workforce Management - Intern")."""
    if not _CFG.get("exclude_senior_management", True):
        return False
    t = _norm_title(title)
    if _contains_any(t, _CFG.get("management_keywords", [])):
        return True
    if re.search(r"\bmanag(?:ement|ing)\b", t, re.IGNORECASE) and not _TECH_MANAGEMENT_RE.search(t):
        return True
    return any(pat.search(t) for pat in MANAGEMENT_PATTERNS)


def is_strong_tech_title(title: str) -> bool:
    """Unmistakably technical titles that survive a non-tech word
    ("Data Analyst - Finance", "SAP FICO Consultant")."""
    t = _norm_title(title)
    return any(pat.search(t) for pat in DEV_ROLE_PATTERNS) or _contains_any(t, _CFG.get("strong_tech_keywords", []))


def has_tech_aspect(title: str, department: str = "") -> bool:
    """A legitimate tech aspect in the title itself (data, AI, SAP, cloud,
    software, engineer...), or a clearly technical department."""
    t = _norm_title(title)
    if _contains_any(t, _CFG.get("tech_signal_keywords", [])) or is_strong_tech_title(title):
        return True
    dept = (department or "").replace("-", " ")  # Amazon uses slugs like "software-development"
    return bool(dept) and _contains_any(dept, _CFG.get("tech_departments", []))


def reject_reason(title: str, description: str = "", department: str = "", structured_level: str = None, url: str = ""):
    """Why a posting is filtered out, or None if it should be kept."""
    t_low = (title or "").lower()
    tier, _ = classify_job_tier(title, description, structured_level)
    early_research = any(k in t_low for k in ("intern", "post doc", "postdoc", "postdoctoral", "phd", "fellow"))

    # 1. Management - never wanted, interns included
    if is_management_title(title):
        return "management"

    # 2. Seniority - interns / post-docs / fellowships are exempt ("Research Fellow")
    if is_senior_or_management(title, structured_level, url=url) and not (tier == 1 or early_research):
        return "seniority"

    # 3. Hardware / semiconductor
    if is_hardware_role(title, department, description, url=url):
        return "hardware"

    if _CFG.get("require_tech_role", True):
        # 4. Non-tech functions, unless the title is unmistakably technical. A
        # department label only counts when the title has no tech aspect of its
        # own (Amazon files "System Development Engineer" under ops/finance).
        non_tech = _CFG.get("non_tech_exclude_keywords", [])
        title_tech = _contains_any(_norm_title(title), _CFG.get("tech_signal_keywords", []))
        if not is_strong_tech_title(title) and (
                _contains_any(_norm_title(title), non_tech)
                or (not title_tech and _contains_any((department or "").replace("-", " "), non_tech))):
            return "non-tech function"
        # 5. Must have a real tech aspect (analysts / consultants / interns included)
        if not has_tech_aspect(title, department):
            return "no tech aspect"

    # 6. Experience stated in title / snippet
    min_years = parse_min_years(f"{title} {description}")
    if tier != 1 and min_years is not None and min_years > _CFG.get("max_years_experience_allowed", 3):
        return "experience"

    # 7. Strict entry-level mode (--entry-only)
    if not is_entry_level_or_internship(title, description, structured_level):
        return "not entry level"
    return None


def matches(title: str, description: str = "", department: str = "", structured_level: str = None, url: str = "") -> bool:
    """Combined filter used by main.py."""
    return reject_reason(title, description, department, structured_level, url) is None


INTERN_KEYWORDS = [
    "intern", "internship", "co-op", "coop", "apprentice",
    "apprenticeship", "industrial placement", "summer analyst", "trainee", "traineeship",
    "post doc", "postdoctoral", "research intern", "research fellow", "student intern"
]

FRESHER_KEYWORDS = [
    "fresher", "campus hire", "campus recruitment", "new grad",
    "new graduate", "graduate program", "graduate scheme", "graduate hire",
    "graduate engineer", "early career", "early talent", "associate engineer",
    "junior engineer", "associate software engineer", "associate cybersecurity",
    "entry level", "entry-level", "rotational program"
]

FRESHER_PATTERNS = [
    re.compile(r"\b(?:engineer|engr|developer|analyst|scientist)\s+(?:i|1)\b", re.IGNORECASE),
    re.compile(r"\b(?:sde|swe)\s*(?:i|1)\b", re.IGNORECASE),
    re.compile(r"\b(?:associate|junior|entry\s*level|graduate)\b", re.IGNORECASE),
]


def classify_job_tier(title: str, description: str = "", structured_level: str = None) -> tuple[int, str]:
    """Classifies a qualifying job into priority tiers:
    Tier 1: Internships & Apprenticeships (Priority 1)
    Tier 2: Freshers & Early Talent (0-1 Yrs) (Priority 2)
    Tier 3: Full-Time Tech Roles (1-3 Yrs) (Priority 3)
    """
    combined = f"{title} {description}".replace("_", " ").lower()

    if structured_level:
        lvl = structured_level.lower()
        if any(k in lvl for k in ["intern", "apprentice", "trainee"]):
            return 1, "INTERNSHIP_APPRENTICE"
        if any(k in lvl for k in ["entry", "<1", "new grad", "graduate"]):
            return 2, "FRESHER_CAMPUS"

    # Tier 1: Internships & Apprenticeships
    for w in INTERN_KEYWORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", combined):
            return 1, "INTERNSHIP_APPRENTICE"

    # Tier 2: Freshers & Campus Hires (0-1 Yrs)
    for w in FRESHER_KEYWORDS:
        if re.search(r"\b" + re.escape(w) + r"\b", combined):
            return 2, "FRESHER_CAMPUS"

    for pat in FRESHER_PATTERNS:
        if pat.search(title):
            return 2, "FRESHER_CAMPUS"

    min_years = parse_min_years(combined)
    if min_years in (0, 1):
        return 2, "FRESHER_CAMPUS"

    # Tier 3: Qualified Full-Time Roles (1-3 Yrs)
    return 3, "FULLTIME_1_TO_3_YRS"
