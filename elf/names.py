"""Matching names from different sources."""

import unicodedata


def name_key(name: str) -> tuple[str, ...]:
    """Name without accents, punctuation or word order."""
    plain = name.replace("đ", "dj").replace("Đ", "Dj").replace(".", "").replace("'", "")
    plain = unicodedata.normalize("NFKD", plain)
    plain = "".join(c if c.isalnum() else " " for c in plain if not unicodedata.combining(c))
    return tuple(sorted(plain.lower().split()))
