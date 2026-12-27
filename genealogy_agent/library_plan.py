"""Prioritize historical places and discover US publications in Internet Archive."""

import math
import re
import sqlite3
from collections import defaultdict
from uuid import uuid4

from .library_dedupe import catalog_identity, catalog_imagecount
from .place_queries import _all, _union
from .places import _ADMINS, admin1_name, admin2_name, country_code, place_name

IA_SEARCH = "https://archive.org/advancedsearch.php"
WARS = ((1775, 1783), (1812, 1815), (1846, 1848), (1861, 1865), (1898, 1898), (1917, 1918))
_TITLE_KINDS = tuple(
    (re.compile(pattern), kind, weight)
    for pattern, kind, weight in (
        (r"\b(?:rosters?|adjutant[- ]general|muster rolls?|military records?)\b", "roster", 0.31),
        (r"\b(?:biograph\w*|portrait and biographical record)\b", "biographical", 0.30),
        (r"\b(?:atlas|atlases|plat books?|gazetteers?)\b", "atlas", 0.28),
        (r"\b(?:cemeter(?:y|ies)|burials?|tombstone\w*|graveyard\w*)\b", "cemetery", 0.26),
        (r"\b(?:church\w*|parish\w*|baptism\w*)\b", "church", 0.26),
        (r"\bdirector(?:y|ies)\b", "directory", 0.26),
        (r"\b(?:genealog\w*|family records?)\b", "genealogy", 0.26),
        (r"\b(?:histor(?:y|ies|ical)|chronicles?|centennial|pioneers?|annals)\b", "history", 0.29),
    )
)
_PLURAL_COUNTIES = re.compile(r"\b(?:counties|parishes)\b", re.IGNORECASE)
KINDS = frozenset(kind for _, kind, _ in _TITLE_KINDS if kind != "history") | {
    "county_history",
    "state_history",
    "other",
}


def positive_int(value, name):
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer.")


def priority_places(workflow, *, ancestors_of=None, min_people=5, level="county"):
    positive_int(min_people, "min_people")
    if level not in ("county", "state"):
        raise ValueError("level must be county or state.")
    return _priority_places(workflow, workflow._place_ancestors(ancestors_of), min_people, (level,))


def _priority_places(workflow, scope, min_people, levels, selected=None):
    grouped = defaultdict(lambda: defaultdict(list))
    for row in _all(workflow._presence, scope):
        country, state = row["country"], row["admin1"]
        if not country or not state:
            continue
        start, end = row["start_year"], row["end_year"]
        for level in levels:
            county = row["admin2"] if level == "county" else None
            if level == "county" and not county:
                continue
            key = country, state, county
            if selected is not None and key not in selected:
                continue
            intervals = grouped[key][row["xref"]]
            if start is not None or end is not None:
                intervals.append(
                    (start if start is not None else end, end if end is not None else start)
                )
    places = []
    for (country, state, county), people in grouped.items():
        if len(people) < min_people:
            continue
        start = end = None
        ancestor_years = 0
        for intervals in people.values():
            for lo, hi in _union(intervals):
                start = lo if start is None else min(start, lo)
                end = hi if end is None else max(end, hi)
                ancestor_years += hi - lo + 1
        places.append(
            dict(
                country=country,
                state=state,
                county=county,
                people=len(people),
                ancestor_years=ancestor_years,
                start=start,
                end=end,
            )
        )
    return sorted(
        places,
        key=lambda p: (
            -p["people"],
            -p["ancestor_years"],
            p["country"],
            p["state"],
            p["county"] or "",
        ),
    )


def _phrase(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _war_periods(place):
    start, end = place["start"], place["end"]
    return [
        (first, last)
        for first, last in WARS
        if start is not None and end is not None and start <= last and end >= first
    ]


def _queries(place, wars):
    state_name = place["state"].title()
    state = _phrase(state_name)
    if county := place["county"]:
        name = f"{county.title()} County"
        county_phrase = _phrase(name)
        subject = _phrase(f"{name} ({state_name})")
        joint = f'title:({_phrase(county.title())} AND ("counties" OR "parishes"))'
        yield f"(title:({county_phrase}) AND ({state})) OR {joint}"
        yield f"subject:({subject})"
        yield (
            f'(title:("history" OR "biographical" OR "atlas" OR "centennial" OR "pioneer" '
            f'OR "directory" OR "cemetery" OR "church") AND '
            f"(subject:({county_phrase}) OR description:({county_phrase}))) AND ({state})"
        )
    else:
        history = _phrase(f"History of {state_name}")
        yield (
            f"(title:({state}) OR subject:({state})) "
            f'AND title:("gazetteer" OR "state history" OR {history})'
        )
        if wars:
            yield (
                f"(title:({state}) OR subject:({state}) OR description:({state})) "
                'AND title:("adjutant general" OR "roster" OR "muster rolls")'
            )


def _field(record, key):
    value = record.get(key)
    if isinstance(value, list):
        return " ".join(str(part) for part in value)
    return "" if value is None else str(value)


def _state_matches(state, text):
    # Do not recognize a state name inside a county name, or use a case-folded
    # postal abbreviation (IN, OR, ME, etc.) as a geographic match.
    prefix = r"(?<!west )" if state == "virginia" else ""
    if re.search(rf"{prefix}\b{re.escape(state)}\b(?! (?:county|parish)\b)", place_name(text)):
        return True
    abbreviations = [
        abbr.upper() for abbr, name in _ADMINS["US"].items() if name == state and len(abbr) == 2
    ]
    if any(re.search(rf"(?:[,(\[]\s*|^){abbr}(?!\w)", text) for abbr in abbreviations):
        return True
    # Common older catalog abbreviations appended to a jurisdiction.
    historical = {
        "indiana": "Ind",
        "pennsylvania": "Pa",
        "illinois": "Ill",
        "maryland": "Md",
        "kentucky": "Ky",
        "virginia": "Va",
    }
    return state in historical and bool(
        re.search(
            rf"\b{historical[state]}\.(?!\w)",
            text,
            re.IGNORECASE,
        )
    )


def _county_matches(county, text):
    if re.search(rf"\b{re.escape(county)} (?:county|parish)\b", place_name(text)):
        return True
    for segment in re.split(r"[:;!?()\[\]]", text):
        marker = _PLURAL_COUNTIES.search(segment)
        if marker is None:
            continue
        tail = segment[marker.end() :]
        prefix = re.match(r"\s+of\s+", tail, re.IGNORECASE)
        names = tail[prefix.end() :] if prefix else segment[: marker.start()]
        parts = [
            place_name(part)
            for part in re.split(r",|\band\b|&", names, flags=re.IGNORECASE)
            if part.strip()
        ]
        if len(parts) > 1 and (
            county in parts or re.search(rf"\bof (?:the )?{re.escape(county)}$", parts[0])
        ):
            return True
    return False


def _candidate(place, record, wars):
    identifier = _field(record, "identifier")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", identifier) or identifier in (".", ".."):
        return None
    title = _field(record, "title")
    date = re.match(r"^([0-9]{4})(?![0-9])", _field(record, "date"))
    if not date or not 1 <= (year := int(date[1])) <= 1928:
        return None
    title_key = place_name(title)
    subject = _field(record, "subject")
    heading = f"{title} {subject}"
    description = _field(record, "description")
    state, county = place["state"], place["county"]
    state_heading = _state_matches(state, heading)
    state_description = _state_matches(state, description)
    if not (state_heading or state_description):
        return None
    county_title = county_heading = county_description = False
    if county:
        county_title = _county_matches(county, title)
        county_heading = county_title or _county_matches(county, subject)
        county_description = _county_matches(county, description)
        if not (county_heading or county_description):
            county = None
    named_county_history = county and re.search(
        rf"\bhistory of (?:the )?{re.escape(county)} county\b",
        title_key,
    )
    if named_county_history:
        kind, pattern_weight = "county_history", 0.33
    else:
        kind, pattern_weight = next(
            ((kind, weight) for pattern, kind, weight in _TITLE_KINDS if pattern.search(title_key)),
            ("other", 0),
        )
    if kind == "history":
        kind = "county_history" if county else "state_history"
        if county_title and _PLURAL_COUNTIES.search(title):
            pattern_weight = 0.33
    if not county and kind == "roster" and (not wars or year < wars[0][0]):
        return None
    exact_place = (
        state_heading
        and (not county or county_heading)
        or county_title
        and county_description
        and state_description
    )
    location_weight = 0.55 if exact_place else 0.23 if state_heading or county_heading else 0.12
    if place["county"] and not county:
        location_weight *= 0.5
    reason = []
    if exact_place:
        reason.append("place in title or subject")
    elif location_weight:
        reason.append("partial place match")
    if pattern_weight:
        reason.append(kind.replace("_", " "))
    year_weight = 0.07 if 1870 <= year <= 1925 else 0.02
    downloads = _field(record, "downloads")
    popularity = min(0.04, math.log10(int(downloads) + 1) * 0.008) if downloads.isdecimal() else 0
    relevance = round(min(1, location_weight + pattern_weight + year_weight + popularity), 4)
    work_key, volume_no = catalog_identity(title, year, record.get("volume"))
    return {
        "source": "internet_archive",
        "external_id": identifier,
        "title": title,
        "year": year,
        "work_key": work_key,
        "volume_no": volume_no,
        "imagecount": catalog_imagecount(record.get("imagecount")),
        "url": f"https://archive.org/details/{identifier}",
        "kind": kind,
        "country": place["country"],
        "state": state,
        "county": county,
        "relevance": relevance,
        "reason": "; ".join(reason) or "publication date",
    }


def _rank(volume):
    return -(volume["relevance"] or 0), volume["external_id"]


def discover(place, *, http):
    """Find and rank public-domain-era US titles, without downloading books."""
    if place["country"] != "US":
        return []
    wars = _war_periods(place)
    candidates = {}
    for query in _queries(place, wars):
        data = http.get_json(
            {
                "q": f"({query}) AND mediatype:texts AND date:[* TO 1928]",
                "fl[]": [
                    "identifier",
                    "title",
                    "date",
                    "subject",
                    "description",
                    "downloads",
                    "volume",
                    "imagecount",
                ],
                "rows": 50,
                "output": "json",
            }
        )
        for record in data["response"]["docs"]:
            if candidate := _candidate(place, record, wars):
                identifier = candidate["external_id"]
                if identifier not in candidates or _rank(candidate) < _rank(candidates[identifier]):
                    candidates[identifier] = candidate
    return sorted(candidates.values(), key=_rank)


def _place_key(place):
    return place["country"], place["state"], place["county"] or None


def _explicit_places(places):
    if not isinstance(places, list) or not places:
        raise ValueError("places must be a nonempty list of place objects.")
    cleaned = {}
    for value in places:
        if (
            not isinstance(value, dict)
            or value.keys() - {"country", "state", "county"}
            or not isinstance(value.get("country"), str)
            or not isinstance(value.get("state"), str)
            or not value["state"].strip()
            or (value.get("county") is not None and not isinstance(value["county"], str))
        ):
            raise ValueError("Each place needs country and state strings, and an optional county.")
        country = country_code(value["country"])
        if not country:
            raise ValueError("Each place needs a recognized country.")
        state = admin1_name(country, value["state"])
        county = admin2_name(value.get("county") or "") or None
        cleaned[country, state, county] = dict(
            country=country,
            state=state,
            county=county,
            people=0,
            ancestor_years=0,
            start=None,
            end=None,
        )
    return cleaned


def discover_job(store, query, *, http):
    place = query["place"]
    candidates = discover(place, http=http)[: query["max_volumes_per_place"]]
    for row in candidates:
        store.upsert_volume(expected_status="candidate", prefer_higher_relevance=True, **row)


def plan_library(
    workflow,
    *,
    ancestors_of=None,
    min_people=5,
    max_volumes_per_place=8,
    places=None,
    xref=None,
    discover_now=False,
):
    positive_int(max_volumes_per_place, "max_volumes_per_place")
    positive_int(min_people, "min_people")
    if type(discover_now) is not bool:
        raise ValueError("discover_now must be a boolean.")
    if xref is not None and (not isinstance(xref, str) or not xref.strip()):
        raise ValueError("xref must be a person name or GEDCOM xref.")
    if ancestors_of and xref:
        raise ValueError("Provide ancestors_of or xref, not both.")
    explicit = _explicit_places(places) if places is not None else None
    if discover_now and (explicit is None or len(places) > 5):
        raise ValueError("discover_now requires an explicit list of at most five places.")
    if xref:
        person = workflow._person_ref(xref).xref
        scope = {person}
        scope.update(
            member["xref"]
            for line in workflow.lines_for(person)["lines"]
            for member in line["generations"]
        )
    else:
        scope = workflow._place_ancestors(ancestors_of)
    priorities = _priority_places(
        workflow,
        scope,
        1 if xref or explicit else min_people,
        ("county", "state"),
        selected=explicit,
    )
    if explicit:
        explicit.update((_place_key(place), place) for place in priorities)
        priorities = list(explicit.values())
    store = workflow.library_store()
    path = str(store.path)
    jobs = [
        dict(
            tree=workflow.tree_name,
            person_xref="",
            source="library_discover",
            query=dict(
                place={key: place[key] for key in ("country", "state", "county", "start", "end")},
                max_volumes_per_place=max_volumes_per_place,
                library_db=path,
            ),
            retry_terminal=True,
            priority=place["people"],
        )
        for place in priorities
        if place["country"] == "US"
    ]
    if discover_now:
        http = workflow.library_http()
        for job in jobs:
            discover_job(store, job["query"], http=http)
        queued = []
    else:
        queued = workflow.store.enqueue_source_searches(jobs) if jobs else []
    keys = {_place_key(place) for place in priorities}
    keys.update((country, state, None) for country, state, _ in list(keys))
    candidates = sorted(
        (v for v in store.volumes() if any(_place_key(place) in keys for place in v["places"])),
        key=_rank,
    )
    pending = queue_pending_matches(workflow.store, store)
    tree = workflow.tree_name
    matched = store.matched_volume_ids(tree)
    match_jobs = [
        _volume_job(tree, path, volume, "library_match")
        for volume in candidates
        if volume["status"] == "indexed"
        and volume["id"] not in matched
        and (tree, volume["id"]) not in pending
    ]
    for volume in candidates:
        volume.pop("fingerprint")
    return {
        "places": priorities,
        "queued_discoveries": queued,
        "existing_candidates": candidates,
        "queued_matches": [id for (name, _), id in pending.items() if name == tree]
        + (workflow.store.enqueue_source_searches(match_jobs) if match_jobs else []),
    }


def _volume_job(tree, path, volume, source, **query):
    return dict(
        tree=tree,
        person_xref="",
        source=source,
        query={"volume_id": volume["id"], "library_db": path, **query},
        retry_terminal=True,
        priority=volume["relevance"] or 0,
    )


def queue_pending_matches(evidence, store, *, now=None):
    pending = store.pending_matches()
    if not pending:
        return {}
    jobs = [
        _volume_job(
            job["tree"],
            str(store.path),
            {"id": job["volume_id"], "relevance": job["relevance"]},
            "library_match",
            rematch=job["token"],
        )
        for job in pending
    ]
    ids = evidence.enqueue_source_searches(jobs, now=now)
    store.clear_pending_matches(pending)
    return {(job["tree"], job["volume_id"]): id for job, id in zip(pending, ids, strict=True)}


def dedupe_library(evidence, store, *, dry_run=False, volume_id=None, now=None):
    result = store.dedupe(
        dry_run=dry_run,
        volume_id=volume_id,
        requests_for=lambda id: evidence.library_match_requests(store.path, id),
    )
    if not dry_run:
        queue_pending_matches(evidence, store, now=now)
    return result


def _selected_volumes(store, volume_ids):
    if not isinstance(volume_ids, (list, tuple)) or not volume_ids:
        raise ValueError("volume_ids must be a nonempty list of positive integers.")
    for identifier in volume_ids:
        positive_int(identifier, "volume_ids entries")
    volumes, redirected = {}, set()
    for identifier in dict.fromkeys(volume_ids):
        volume = store.volume(identifier, resolve_duplicate=True)
        if volume is None:
            raise LookupError(f"Unknown library volume: {identifier}")
        if volume["id"] != identifier:
            redirected.add(volume["id"])
        volumes[volume["id"]] = volume
    return list(volumes.values()), redirected


def enqueue_library(workflow, volume_ids=None, *, all_candidates_above=None):
    if volume_ids is not None and all_candidates_above is not None:
        raise ValueError("Provide volume_ids or all_candidates_above, not both.")
    if volume_ids is None:
        if all_candidates_above is None:
            all_candidates_above = 0.6
        if type(all_candidates_above) not in (float, int) or not 0 <= all_candidates_above <= 1:
            raise ValueError("all_candidates_above must be a number from 0 to 1.")
    store = workflow.library_store()
    redirected = set()
    if volume_ids is None:
        volumes = [
            volume
            for volume in store.volumes()
            if volume["status"] in ("candidate", "indexed")
            and (volume["relevance"] or 0) >= all_candidates_above
        ]
    else:
        volumes, redirected = _selected_volumes(store, volume_ids)
    downloads = [volume for volume in volumes if volume["status"] in ("candidate", "failed")]
    tree = workflow.tree_name
    pending = queue_pending_matches(workflow.store, store)
    matched = store.matched_volume_ids(tree)
    matches = [
        volume
        for volume in volumes
        if volume["id"] not in matched
        and (
            volume["status"] == "indexed"
            or volume["id"] in redirected
            and volume["status"] in ("queued", "fetching", "fetched")
        )
    ]
    for volume in downloads:
        if volume["source"] != "internet_archive" or not 1 <= (volume["year"] or 0) <= 1928:
            raise ValueError(f"Volume {volume['id']} is not eligible for automatic download.")
    path = str(store.path)
    claimed = [
        volume
        for volume in downloads
        if store.set_status(
            volume["id"],
            "queued",
            expected_status=volume["status"],
        )
    ]
    jobs = [_volume_job(tree, path, volume, "library_ia") for volume in claimed]
    jobs.extend(
        _volume_job(tree, path, volume, "library_match")
        for volume in matches
        if (tree, volume["id"]) not in pending
    )
    try:
        job_ids = workflow.store.enqueue_source_searches(jobs) if jobs else []
    except sqlite3.Error:
        for volume in claimed:
            store.set_status(volume["id"], volume["status"], expected_status="queued")
        raise
    job_ids.extend(pending[key] for volume in matches if (key := (tree, volume["id"])) in pending)
    return {"volume_ids": [volume["id"] for volume in claimed + matches], "job_ids": job_ids}


def rematch_library(workflow, volume_ids=None):
    store = workflow.library_store()
    if volume_ids is None:
        volumes = store.volumes(status="indexed")
    else:
        volumes, redirected = _selected_volumes(store, volume_ids)
        for volume in volumes:
            waiting_for_keeper = volume["id"] in redirected and volume["status"] in (
                "queued",
                "fetching",
                "fetched",
            )
            if volume["status"] != "indexed" and not waiting_for_keeper:
                raise ValueError(f"Volume {volume['id']} is not indexed.")
    path = str(store.path)
    # An explicit rerun must not deduplicate against a previously completed match job.
    attempt = uuid4().hex
    jobs = [
        _volume_job(workflow.tree_name, path, volume, "library_match", rematch=attempt)
        for volume in volumes
    ]
    return {
        "volume_ids": [volume["id"] for volume in volumes],
        "job_ids": workflow.store.enqueue_source_searches(jobs) if jobs else [],
    }
