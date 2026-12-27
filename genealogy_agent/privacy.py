"""Determine whether historical person data is eligible for public processing."""

from datetime import date


def classify(person, tree, *, today=None):
    """Unknown birth without a recorded death is private, regardless of family context."""
    boundary = (today or date.today()).year - 100
    if person.death_recorded or person.death_date or person.death_place:
        return "public"
    birth = person.birth_year
    if birth is not None and birth <= boundary:
        return "public"
    return "private"
