"""
Shared municipal classification patterns.

Used by both legal_query_classifier.py and query_classifier.py to avoid duplication.
"""

# Municipal keywords for regex patterns - used to build pattern strings
MUNICIPAL_KEYWORDS = [
    "kmc",
    "kolkata municipal corporation",
    "municipal commissioner",
    "ulb",
    "urban local body",
    "municipal law",
    "municipal codes?",
    "city law",
    "local government",
    "municipality",
    "municipalities",
    "civic body",
    "municipal corporation",
    "municipal council",
    "ward",
    "ward committee",
    "councillor",
    "municipal",
    "licen[cs]e",
    "shop",
    "complaint",
    "hawkers?",
    "waste",
    "property tax",
    "building",
    "byelaws?",
    "by-laws?",
]

# Legacy classifier municipal pattern (single combined regex)
MUNICIPAL_PATTERN_LEGACY = (
    r"\b(kmc|kolkata\s+municipal\s+corporation|municipal\s+commissioner|ulb|urban\s+local\s+body"
    r"|municipal\s+law|municipal\s+codes?|city\s+law|local\s+government"
    r"|municipality|municipalities|civic\s+body|municipal\s+corporation"
    r"|municipal\s+council|ward|ward\s+committee|councillor|municipal)\b"
)

# Legal classifier municipal patterns (list of individual patterns)
MUNICIPAL_PATTERNS_LEGAL = [
    r"\bKMC\b",
    r"\bKolkata\s+Municipal\s+Corporation\b",
    r"\bmunicipal\s+commissioner\b",
    r"\bULB\b",
    r"\bUrban\s+Local\s+Body\b",
    r"\bmunicipal\s+law\b",
    r"\bmunicipal\s+codes?\b",
    r"\bcity\s+law\b",
    r"\blocal\s+government\b",
    r"\bmunicipality\b",
    r"\bmunicipalities\b",
    r"\bcivic\s+body\b",
    r"\bmunicipal\s+corporation\b",
    r"\bmunicipal\s+council\b",
    r"\bward\b",
    r"\bward\s+committee\b",
    r"\bcouncillor\b",
    r"\bmunicipal\b",
    r"\blicen[cs]e\b",
    r"\bshop\b",
    r"\bcomplaint\b",
    r"\bhawkers?\b",
    r"\bwaste\b",
    r"\bproperty\s+tax\b",
    r"\bbuilding\b",
    r"\bbyelaws?\b",
    r"\bby-laws?\b",
]