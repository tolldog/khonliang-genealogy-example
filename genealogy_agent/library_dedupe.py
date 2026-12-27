"""Bibliographic identities and OCR resemblance for Internet Archive scans."""

import re
import struct
import unicodedata
from heapq import nsmallest
from zlib import crc32

_NUMBER = r"(?:[1-9][0-9]*|0+[1-9][0-9]*|[ivxlcdm]+)"
_DESIGNATOR = re.compile(
    rf"\b(?P<kind>volumes?|vols?|v|parts?|pts?)(?:\.\s*|\s+)(?P<number>{_NUMBER})\b"
    rf"(?!\s*(?:[-–—/&,]|\band\b|\bto\b)\s*{_NUMBER}\b)",
    re.IGNORECASE,
)
_SINGLE = re.compile(r"\b(?:in (?:one|a single|1) volume|single volume)\b", re.IGNORECASE)
_SINGLE_VALUE = re.compile(r"(?:one|a single|single|1)\s+volume", re.IGNORECASE)
_WORD = re.compile(r"[^\W\d_]+")
_ROMAN = re.compile(r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})")
_ROMAN_VALUES = dict(zip("IVXLCDM", (1, 5, 10, 50, 100, 500, 1000), strict=True))

_SIGNATURE_SIZE = 256
_SHINGLE_WORDS = 5
_MIN_SHINGLES = 64
_MIN_JACCARD = 0.62
_MIN_CONTAINMENT = 0.80
# At least 26 shared samples in a full sketch before trusting a containment estimate.
_CONTAINMENT_JACCARD_FLOOR = 0.10


def _fold(text):
    return "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )


def _number(text):
    if text.isascii() and text.isdecimal():
        return str(int(text)) if int(text) else None
    roman = text.upper()
    if not roman or not _ROMAN.fullmatch(roman):
        return None
    values = [_ROMAN_VALUES[c] for c in roman]
    return str(
        sum(-v if i + 1 < len(values) and v < values[i + 1] else v for i, v in enumerate(values))
    )


def _designators(text):
    parts = {}
    spans = []
    for match in _DESIGNATOR.finditer(text):
        if number := _number(match["number"]):
            kind = "part" if match["kind"].lower().startswith("p") else "volume"
            parts.setdefault(kind, set()).add(number)
            spans.append(match.span())
    return parts, spans


def _metadata_volume(value):
    if isinstance(value, list):
        if len(value) != 1:
            return None, None
        value = value[0]
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None, None
    text = str(value).strip()
    if not text:
        return None, None
    if _SINGLE.fullmatch(text) or _SINGLE_VALUE.fullmatch(text):
        return {}, "single"
    if number := _number(text):
        return {"volume": {number}}, None
    parts, spans = _designators(text)
    if not spans or _without_spans(text, spans).strip(" ,;:/()[]"):
        return None, None
    return parts, None


def _without_spans(text, spans):
    for start, end in reversed(spans):
        text = text[:start] + " " + text[end:]
    return text


def catalog_identity(title, year, volume=None):
    """Return a title/year key and a known volume/part discriminator, if unambiguous."""
    title = title or ""
    parts, spans = _designators(title)
    single = bool(_SINGLE.search(title))
    base = _SINGLE.sub(" ", _without_spans(title, spans))
    normalized = " ".join(re.findall(r"[^\W_]+", _fold(base)))
    work_key = f"{normalized}|{year}" if normalized and year is not None else None
    metadata, metadata_single = _metadata_volume(volume)
    if metadata_single:
        return work_key, metadata_single
    if metadata:
        parts.update(metadata)
    elif volume not in (None, "", []):
        return work_key, None
    if any(len(numbers) != 1 for numbers in parts.values()):
        return work_key, None
    number = next(iter(parts.get("volume", ())), None)
    part = next(iter(parts.get("part", ())), None)
    if part:
        number = f"{number}:part:{part}" if number else f"part:{part}"
    return work_key, number or ("single" if single else None)


def catalog_imagecount(value):
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if isinstance(value, (str, int)) and str(value).isascii() and str(value).isdecimal():
        return int(value) or None
    return None


def fingerprint(texts):
    """Bottom-k MinHash sketch of distinct five-word shingles, bounded by page breaks."""
    hashes = set()
    for text in texts:
        if not text:
            continue
        words = [word for word in _WORD.findall(_fold(text)) if len(word) >= 3 and word.isalpha()]
        hashes.update(
            crc32(" ".join(words[i : i + _SHINGLE_WORDS]).encode())
            for i in range(len(words) - _SHINGLE_WORDS + 1)
        )
    sample = nsmallest(_SIGNATURE_SIZE, hashes)
    return struct.pack(f"<{len(sample)}I", *sample), len(hashes)


def scores(first, second):
    """Estimate Jaccard from the union sample and derive smaller-in-larger containment."""
    left, right = sorted((first, second), key=lambda row: row["shingles"])
    smaller, larger = left["shingles"], right["shingles"]
    if not smaller:
        return 0.0, 0.0
    a = {value for (value,) in struct.iter_unpack("<I", left["fingerprint"])}
    b = {value for (value,) in struct.iter_unpack("<I", right["fingerprint"])}
    union = nsmallest(_SIGNATURE_SIZE, a | b)
    jaccard = sum(value in a and value in b for value in union) / len(union)
    containment = min(1.0, jaccard * (1 + larger / smaller) / (1 + jaccard))
    return jaccard, containment


def duplicate_scores(first, second):
    """Return resemblance scores only when the evidence is strong enough to merge scans."""
    first_no, second_no = first["volume_no"], second["volume_no"]
    if first_no and second_no and first_no != second_no:
        return None
    if min(first["shingles"], second["shingles"]) < _MIN_SHINGLES:
        return None
    jaccard, containment = scores(first, second)
    if jaccard >= _MIN_JACCARD or (
        jaccard >= _CONTAINMENT_JACCARD_FLOOR and containment >= _MIN_CONTAINMENT
    ):
        return round(jaccard, 6), round(containment, 6)
    return None


def keeper_rank(row):
    google = (
        row["external_id"].lower().endswith("goog")
        or "google" in (row["contributor"] or "").casefold().split()
    )
    indexed = row["indexed_at"] or row["fetched_at"]
    return (
        not row["decided"],
        indexed is None,
        indexed or "",
        google,
        -(row["pages"] or 0),
        row["id"],
    )
