"""Determine whether historical person data is eligible for public processing."""

import re
from datetime import date


def classify(person, tree, *, today=None):
    """Unknown birth without a recorded death is private, regardless of family context."""
    boundary = (today or date.today()).year - 100
    if person.death_recorded or person.death_date or person.death_place:
        return "public"
    birth = person.birth_date.strip().upper()
    years = [int(year) for year in re.findall(r"(?<!\d)[1-9]\d{3}(?!\d)", birth)]
    if (not years or re.search(r"\b(?:AFT|AFTER)\b", birth)
            or (birth.startswith("FROM ") and " TO " not in birth)):
        return "private"
    latest = max(years)
    if re.match(r"^(?:ABT|ABOUT|CAL|EST|CIRCA|CA\.?)\b|^~", birth):
        latest += 5  # Approximate dates are not precise evidence near the privacy boundary.
    if latest <= boundary:
        return "public"
    return "private"
