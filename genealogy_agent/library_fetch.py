"""Download and split publicly available Internet Archive OCR derivatives."""

import re
from io import BytesIO
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import requests

from .external.http import DEFAULT_USER_AGENT, PoliteClient, RateLimited, RetryableRequestError


class FetchError(ValueError):
    """A permanent failure with a safe description for the persistent queue."""


class RightsRejected(FetchError):
    """The item metadata does not permit an automatic OCR download."""


class DailyBudgetReached(Exception):
    def __init__(self, until):
        self.until = until


class ArchiveHTTP:
    """Apply the queue's request reservation to each download and CDN redirect."""

    def __init__(self, session, reserve):
        self.session = session
        self.reserve = reserve
        self.policy = PoliteClient(
            "", 1, session=session, retry_after_floor_s=60, retry_after_cap_s=None
        )

    def get(self, url):
        for _ in range(6):
            target = urlsplit(url)
            host = target.hostname or ""
            if (
                target.scheme != "https"
                or target.username is not None
                or not (host == "archive.org" or host.endswith(".archive.org"))
            ):
                raise FetchError("Internet Archive download redirected outside archive.org.")
            self.reserve()
            try:
                # Whole-volume OCR files run to tens of megabytes; IA can be slow to start.
                response = self.session.get(
                    url,
                    timeout=90,
                    allow_redirects=False,
                    headers={"User-Agent": DEFAULT_USER_AGENT},
                )
            except (requests.Timeout, requests.ConnectionError):
                raise RetryableRequestError(
                    "Internet Archive connection or timeout failure."
                ) from None
            except requests.RequestException:
                raise FetchError("Internet Archive request failed.") from None
            if response.status_code in (301, 302, 303, 307, 308) and response.headers.get(
                "Location"
            ):
                url = urljoin(url, response.headers["Location"])
                response.close()
                continue
            return response
        raise FetchError("Too many Internet Archive download redirects.")


def _get(http, url):
    response = http.get(url)
    status = response.status_code
    if status in (404, 410):
        return None
    if status == 429:
        policy = (
            http.policy
            if isinstance(http, ArchiveHTTP)
            else PoliteClient("", 1, session=http, retry_after_floor_s=60, retry_after_cap_s=None)
        )
        raise RateLimited(policy._retry_after(response.headers.get("Retry-After", "")))
    if 500 <= status < 600 or status == 408:
        raise RetryableRequestError(f"Internet Archive returned HTTP {status}.")
    if not 200 <= status < 300:
        raise FetchError(f"Internet Archive returned HTTP {status}.")
    return response


def _tag(element):
    return element.tag.rpartition("}")[2].upper()


def _xml_pages(content):
    pages = []
    stack = []
    page = None
    for event, element in ElementTree.iterparse(BytesIO(content), events=("start", "end")):
        if event == "start":
            stack.append(element)
            if page is None and _tag(element) in ("OBJECT", "PAGE"):
                page = element
            continue
        stack.pop()
        if element is page:
            lines = [line for line in page.iter() if _tag(line) == "LINE"] or [page]
            pages.append(
                "\n".join(
                    " ".join(
                        "".join(word.itertext()).strip()
                        for word in line.iter()
                        if _tag(word) == "WORD"
                    )
                    for line in lines
                )
            )
            page = None
        if page is None and stack:
            stack[-1].remove(element)
    return pages


def _page_labels(response):
    if response is None:
        return {}
    try:
        payload = response.json()
    except ValueError:
        return {}
    rows = payload.get("pages", []) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return {}
    labels = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("pageNumber") in (None, ""):
            continue
        try:
            labels[int(row["leafNum"])] = str(row["pageNumber"])
        except (KeyError, TypeError, ValueError):
            continue
    return labels


def _validate_identifier(identifier):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", identifier):
        raise FetchError("Invalid Internet Archive identifier.")


def _marked(value):
    return str(value).strip().lower() in {"true", "1", "yes"}


def _values(value):
    return value if isinstance(value, list) else [value]


def _rights_text(value):
    return " ".join(re.sub(r"[_-]+", " ", str(value).lower()).split())


def check_rights(identifier, year, http):
    """Return the public OCR formats and catalog metadata from a single IA request."""
    _validate_identifier(identifier)
    response = _get(http, f"https://archive.org/metadata/{identifier}")
    if response is None:
        raise RightsRejected("Internet Archive item metadata is unavailable.")
    try:
        item = response.json()
        metadata = item["metadata"]
        files = item["files"]
        if not isinstance(metadata, dict) or not isinstance(files, list):
            raise TypeError
    except (KeyError, TypeError, ValueError):
        raise RightsRejected("Internet Archive item metadata is incomplete.") from None

    if _marked(metadata.get("access-restricted-item")) or _marked(
        item.get("access-restricted-item")
    ):
        raise RightsRejected("Internet Archive marks this item as access restricted.")
    collection = {str(value).strip().lower() for value in _values(metadata.get("collection"))}
    if collection & {"inlibrary", "printdisabled", "lendinglibrary"}:
        raise RightsRejected(
            "Internet Archive lists this item in a lending or restricted collection."
        )

    statuses = {_rights_text(value) for value in _values(metadata.get("possible-copyright-status"))}
    rights = statuses | {_rights_text(value) for value in _values(metadata.get("rights"))}
    for statement in rights:
        # Remove affirmative out-of-copyright wording before checking for restrictions.
        restricted = re.sub(r"\b(?:not|no longer) in copyright\b", "", statement)
        if re.search(
            r"\b(?:in copyright|not (?:in (?:the )?)?public domain|"
            r"under copyright|copyright(?:ed| protected)|all rights reserved)\b",
            restricted,
        ):
            raise RightsRejected(
                "Internet Archive metadata indicates that the item is not public domain."
            )

    dates = [
        match[0]
        for value in _values(metadata.get("date"))
        if (match := re.search(r"(?<!\d)\d{4}(?!\d)", str(value)))
    ]
    publication_year = max(map(int, dates), default=year)
    if not (
        statuses & {"not in copyright", "public domain"}
        or isinstance(publication_year, int)
        and 1 <= publication_year <= 1928
    ):
        raise RightsRejected(
            "Publication date is not in the public-domain era "
            "and no public-domain status is recorded."
        )

    formats = {
        fmt
        for fmt in ("xml", "txt")
        if any(
            isinstance(file, dict)
            and file.get("name") == f"{identifier}_djvu.{fmt}"
            and not _marked(file.get("private"))
            for file in files
        )
    }
    if not formats:
        raise RightsRejected("Internet Archive item has no public OCR derivative.")
    return formats, metadata


def fetch_internet_archive(identifier, http, *, formats=("xml", "txt")):
    """Return zero-based scan pages, with printed labels when IA provides them."""
    _validate_identifier(identifier)
    prefix = f"https://archive.org/download/{identifier}/{identifier}"
    xml = _get(http, f"{prefix}_djvu.xml") if "xml" in formats else None
    pages = []
    if xml is not None:
        try:
            pages = _xml_pages(xml.content)
        except ElementTree.ParseError:
            pass
    if not any(page.strip() for page in pages):
        text = _get(http, f"{prefix}_djvu.txt") if "txt" in formats else None
        if text is None:
            raise FetchError("No usable Internet Archive OCR derivative is available.")
        pages = text.content.decode("utf-8-sig", errors="replace").split("\f")
        if pages[-1] == "":
            pages.pop()
        if not any(page.strip() for page in pages):
            raise FetchError("Internet Archive OCR contains no page text.")
    labels = _page_labels(_get(http, f"{prefix}_page_numbers.json"))
    return [
        (page_no, labels.get(page_no, str(page_no + 1)), text) for page_no, text in enumerate(pages)
    ]
