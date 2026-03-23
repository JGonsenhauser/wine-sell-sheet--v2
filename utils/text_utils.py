"""
Text normalization helpers for fuzzy wine matching.
"""

import re


def normalize(text: str) -> str:
    """Lowercase, strip punctuation and extra whitespace for comparison."""
    if not text:
        return ""
    text = text.lower()
    text = re.sub(r"[^\w\s]", " ", text)   # replace punctuation with space
    text = re.sub(r"\s+", " ", text)         # collapse whitespace
    return text.strip()


# Common words to strip when matching producer names
_NOISE_WORDS = {
    "winery", "vineyards", "vineyard", "estates", "estate",
    "cellars", "cellar", "wines", "wine", "the", "and", "&",
    "domaine", "chateau", "château", "bodega", "bodegas",
}


def normalize_producer(name: str) -> str:
    """Normalize a producer name by removing common noise words."""
    tokens = normalize(name).split()
    filtered = [t for t in tokens if t not in _NOISE_WORDS]
    return " ".join(filtered) if filtered else normalize(name)
