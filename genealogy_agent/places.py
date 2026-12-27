"""Canonical, offline place identities and source coverage."""

import re
import unicodedata
from dataclasses import dataclass, fields
from functools import lru_cache
from math import asin, cos, exp, radians, sin, sqrt


def place_name(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(re.sub(r"[^\w]+", " ", "".join(
        c for c in folded if not unicodedata.combining(c)
    )).split())


def _aliases(definitions):
    return {place_name(alias): name for name, *aliases in (
        entry.split(":") for entry in definitions.split("|")
    ) for alias in (name, *aliases)}


_COUNTRIES = _aliases(
    "US:USA:U.S.:U.S.A.:United States:United States of America:America|"
    "GB:UK:U.K.:United Kingdom:Great Britain:Britain|"
    "DE:Germany:Deutschland:German Empire|CH:Switzerland:Schweiz:Suisse:Svizzera|"
    "NL:Netherlands:The Netherlands:Holland:Nederland|AU:Australia|"
    "FR:France|BE:Belgium:Belgique:België|IE:Ireland:Eire|CA:Canada|MX:Mexico|"
    "AT:Austria|PL:Poland|IT:Italy|ES:Spain|PT:Portugal|SE:Sweden|NO:Norway|"
    "FI:Finland|DK:Denmark|IS:Iceland|RU:Russia|UA:Ukraine|CZ:Czech Republic:Czechia:Bohemia|"
    "HU:Hungary|GR:Greece|TR:Turkey|RO:Romania|NZ:New Zealand|BR:Brazil|AR:Argentina|"
    "CN:China|JP:Japan|IN:India|PH:Philippines|ZA:South Africa|SR:Suriname"
)
_ADMINS = {
    "US": _aliases(
        "alabama:AL|alaska:AK|arizona:AZ|arkansas:AR|california:CA|colorado:CO|"
        "connecticut:CT|delaware:DE|district of columbia:DC|florida:FL|georgia:GA|"
        "hawaii:HI|idaho:ID|illinois:IL|indiana:IN|iowa:IA|kansas:KS|kentucky:KY|"
        "louisiana:LA|maine:ME|maryland:MD|massachusetts:MA|michigan:MI|minnesota:MN|"
        "mississippi:MS|missouri:MO|montana:MT|nebraska:NE|nevada:NV|new hampshire:NH|"
        "new jersey:NJ|new mexico:NM|new york:NY|north carolina:NC|north dakota:ND|"
        "ohio:OH|oklahoma:OK|oregon:OR|pennsylvania:PA|rhode island:RI|"
        "south carolina:SC|south dakota:SD|tennessee:TN|texas:TX|utah:UT|vermont:VT|"
        "virginia:VA|washington:WA|west virginia:WV|wisconsin:WI|wyoming:WY"
    ),
    "GB": _aliases("england|scotland|wales|northern ireland"),
    "DE": _aliases(
        "baden wurttemberg:Württemberg:Kingdom of Württemberg:Wuerttemberg:Wurttemberg:"
        "Baden:Baden-Württemberg:Grand Duchy of Baden:Kraichgau|"
        "rhineland palatinate:Rheinland-Pfalz:Pfalz:Palatinate:Rhineland|"
        "hessen:Hesse|brandenburg:Preußen:Preussen:Prussia:Kingdom of Prussia|"
        "bavaria:Bayern|berlin|bremen|hamburg|lower saxony:Niedersachsen|"
        "mecklenburg western pomerania:Mecklenburg-Vorpommern|"
        "north rhine westphalia:Nordrhein-Westfalen|saarland|saxony:Sachsen|"
        "saxony anhalt:Sachsen-Anhalt|schleswig holstein|thuringia:Thüringen"
    ),
    "CH": _aliases(
        "aargau:AG|appenzell ausserrhoden:AR|appenzell innerrhoden:AI:Appenzell|"
        "basel landschaft:BL|basel stadt:BS:Basel|bern:BE:Berne|fribourg:FR:Freiburg|"
        "geneva:GE:Genève|glarus:GL|graubunden:GR:Grisons|jura:JU|lucerne:LU:Luzern|"
        "neuchatel:NE|nidwalden:NW|obwalden:OW|schaffhausen:SH|schwyz:SZ|solothurn:SO|"
        "st gallen:SG:Sankt Gallen|ticino:TI|thurgau:TG|uri:UR|valais:VS:Wallis|"
        "vaud:VD|zug:ZG|zurich:ZH"
    ),
    "NL": _aliases(
        "drenthe:DR|flevoland:FL|friesland:FR:Fryslân|gelderland:GE|groningen:GR|"
        "limburg:LI|north brabant:NB:Noord-Brabant|north holland:NH:Noord-Holland|"
        "overijssel:OV|south holland:ZH:Zuid-Holland|utrecht:UT|zeeland:ZE"
    ),
    "AU": _aliases(
        "new south wales:NSW|queensland:QLD|south australia:SA|tasmania:TAS|"
        "victoria:VIC|western australia:WA|northern territory:NT|"
        "australian capital territory:ACT"
    ),
    "FR": _aliases("grand est:Alsace|hauts de france:Flandre"),
    "BE": _aliases("flanders:Flandre:Vlaanderen|wallonia:Wallonie|brussels:Bruxelles"),
    "CA": _aliases("ontario:ON|quebec:QC|british columbia:BC|alberta:AB|manitoba:MB|"
                   "saskatchewan:SK|nova scotia:NS|new brunswick:NB|newfoundland and labrador:NL|"
                   "prince edward island:PE|yukon:YT|northwest territories:NT|nunavut:NU"),
}
# Prefer usual country-free readings when the same short code exists in multiple countries.
_DEFAULT_ADMIN = {alias: (country, admin) for country, aliases in reversed(_ADMINS.items())
                  for alias, admin in aliases.items()}
_DEFAULT_ADMIN.update({"zh": ("CH", "zurich"), "ge": ("CH", "geneva")})
_COUNTRY_CODES = frozenset(_COUNTRIES.values())
_LEVELS = ("locality", "admin2", "admin1", "country")
_COUNTY = re.compile(r" (county|co|parish|borough|census area)$")
_SITE = re.compile(
    r"\b(church|chapel|cathedral|cemetery|graveyard|courthouse|parish|synagogue|"
    r"meetinghouse|meeting house|hospital|ship|basilica)\b", re.IGNORECASE,
)


def place_site(raw: str, note: str = "") -> str:
    first, sep, _ = raw.partition(",")
    site = _SITE.search(first)
    if site and (not first[site.end():].strip() or first[site.end():].startswith(" of ")) and (
        not sep or raw.count(",") >= 3 or not _COUNTY.search(place_name(first))
    ):
        return first.strip()
    text = note.strip().partition("\n")[0].strip()
    return text if 0 < len(text) <= 120 and _SITE.search(text) else ""


@dataclass(frozen=True, slots=True)
class PlaceKey:
    country: str = ""
    admin1: str = ""
    admin2: str = ""
    locality: str = ""
    extra: str = ""

    @property
    def level(self) -> str:
        return next((level for level in _LEVELS if getattr(self, level)), "")

    @property
    def parts(self) -> tuple[str, ...]:
        return tuple(filter(None, (self.extra, self.locality, self.admin2, self.admin1,
                                   self.country)))

    @property
    def normalized(self) -> str:
        return ", ".join(self.parts)

    @property
    def parish(self) -> str:
        return self.extra

    def region(self) -> "PlaceKey":
        return PlaceKey(self.country, self.admin1)


def admin2_name(value: str) -> str:
    return _COUNTY.sub("", place_name(value))


def admin1_name(country: str, value: str) -> str:
    name = place_name(value)
    return _ADMINS.get(country, {}).get(name, name)


def _infer_admin(name, original):
    if len(name) <= 3 and original.upper() != original:
        return None
    return _DEFAULT_ADMIN.get(name)


@lru_cache(maxsize=8192)
def parse_place(raw: str) -> PlaceKey:
    """Parse small-to-large GEDCOM components without turning a city into a county."""
    first, _, tail = raw.partition(",")
    site = place_site(raw)
    parts = [(name, original.strip()) for original in (tail if site else raw).split(",")
             if (name := place_name(original))]
    if not parts:
        return PlaceKey(extra=place_name(first) if site else "")
    last, original = parts[-1]
    country = _COUNTRIES.get(last, "")
    candidate = _infer_admin(last, original)
    # ISO codes overlap province/state codes; a named province before them is decisive.
    if country and len(last) == 2 and original.upper() == original and candidate:
        if (len(parts) == 1 and last == "in"
                or len(parts) > 1 and parts[-2][0] not in _ADMINS.get(country, {})):
            country = ""
    if country:
        parts.pop()
    elif not candidate and len(parts) == 1:
        # Unpunctuated exports occasionally append a state or country, e.g. Boston MA.
        for index, char in enumerate(last):
            if char != " ":
                continue
            before, tail = last[:index], last[index + 1:]
            if tail in _COUNTRIES and len(tail) > 2:
                return PlaceKey(_COUNTRIES[tail], locality=before, extra=place_name(site))
            admin = _infer_admin(tail, original.split()[-1]) if len(tail) <= 3 else (
                _DEFAULT_ADMIN.get(tail)
            )
            if admin:
                return PlaceKey(*admin, locality=before, extra=place_name(site))
    admin1 = ""
    if parts:
        if country:
            name = parts[-1][0]
            admin1 = _ADMINS.get(country, {}).get(name, "")
            if admin1 or len(parts) >= (2 if country == "GB" else 3):
                admin1 = admin1 or name
                parts.pop()
        elif candidate:
            country, admin1 = candidate
            parts.pop()
    # A British county/city precedes the constituent nation, not the sovereign state.
    if country == "GB" and admin1 and admin1 not in _ADMINS["GB"].values():
        parts.append((admin1, admin1))
        admin1 = ""
    names = [name for name, _ in parts]
    admin2 = ""
    if names and (_COUNTY.search(names[-1]) or (len(names) >= 2 and country)):
        admin2 = admin2_name(names.pop())
    locality = names.pop() if names else ""
    if site:
        names.insert(0, place_name(site))
    return PlaceKey(country, admin1, admin2, locality, ", ".join(names))


def graph_location(raw: str, *, query: bool = False) -> tuple[str, ...]:
    place = parse_place(raw)
    if place.admin1:
        area = place.admin2 or (place.locality if query or place.country != "US" else "")
        return tuple(filter(None, (area, place.admin1)))
    return (tuple(filter(None, (place.locality, place.admin2)))
            or (place.parts[-1:] if query else ()))


def country_code(value: str) -> str:
    return _COUNTRIES.get(place_name(value), value.upper())


def place_with_hints(raw: str, country: str | None = None, state: str | None = None) -> PlaceKey:
    key = parse_place(raw)
    context = country_code(country) if country else ""
    if not key.parts:
        if not context and state:
            return parse_place(state)
        return PlaceKey(context, admin1_name(context, state) if state else "")
    if context:
        tail = place_name(raw.rsplit(",", 1)[-1])
        if tail in _ADMINS.get(context, {}) and key.country != context:
            # Supply the named country so a state abbreviation cannot be read as an ISO code.
            match = next((alias for alias, code in _COUNTRIES.items()
                          if code == context and len(alias) > 2), context)
            key = parse_place(f"{raw}, {match}")
    if not key.country or not key.admin1 and key.country == context:
        region = admin1_name(context, state) if state else ""
        return PlaceKey(key.country or context, key.admin1 or region,
                        key.admin2, key.locality, key.extra)
    return key


@dataclass(frozen=True, slots=True)
class StoredPlace:
    place_id: int | None = None
    country: str = ""
    admin1: str = ""
    admin2: str = ""
    locality: str = ""
    precision: str = ""
    lat: float | None = None
    lon: float | None = None
    radius_km: float = 0.0
    match_confidence: float = 0.0
    coord_basis: str = "none"
    raw: str = ""
    normalized: str = ""

    @classmethod
    def from_row(cls, row):
        keys = row.keys()
        return cls(**{f.name: row[f.name] for f in fields(cls) if f.name in keys})


def precision(key: PlaceKey) -> str:
    return {"locality": "city", "admin2": "county", "admin1": "state",
            "country": "country", "": ""}[key.level]


def text_place(raw: str) -> StoredPlace:
    key = parse_place(raw)
    return StoredPlace(country=key.country, admin1=key.admin1, admin2=key.admin2,
                       locality=key.locality, precision=precision(key), raw=raw,
                       normalized=key.normalized)


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    a, b = radians(lat1), radians(lat2)
    h = sin((b - a) / 2) ** 2 + cos(a) * cos(b) * sin(radians(lon2 - lon1) / 2) ** 2
    return 12742 * asin(sqrt(min(1, h)))


def place_proximity(a: StoredPlace, b: StoredPlace, *, years_apart=0) -> float:
    """Coarse/undocumented comparisons are neutral; distance discounts uncertainty."""
    if a.precision not in ("city", "county") or b.precision not in ("city", "county"):
        return 0.5
    if a.lat is not None and b.lat is not None:
        gap = max(0.0, distance_km(a.lat, a.lon, b.lat, b.lon) - a.radius_km - b.radius_km)
        score = exp(-max(0, gap - 15) / (90 + max(0, years_apart) * 4))
        if "state centroid" in (a.coord_basis, b.coord_basis):
            return 0.5 + (score - 0.5) * 0.5
        return score
    if a.country and b.country and a.country != b.country:
        return 0.0
    if a.admin1 and b.admin1 and a.admin1 != b.admin1:
        return 0.15
    if a.locality and a.locality == b.locality and (
        a.admin2 == b.admin2 or not (a.admin2 and b.admin2)
    ):
        return 1.0
    if a.admin2 and a.admin2 == b.admin2:
        return 0.9
    if a.admin1 and a.admin1 == b.admin1:
        return 0.7
    return 0.5


def place_similarity(left, right, normalize=text_place) -> float:
    a, b = (tuple(normalize(raw) for raw in values if raw) for values in (left, right))
    return max(place_proximity(x, y) for x in a for y in b) if a and b else 0.3


@dataclass(frozen=True, slots=True)
class Coverage:
    country: str
    admin1: str | None = None
    admin2: str | None = None
    start_year: int | None = None
    end_year: int | None = None
    record_types: tuple[str, ...] = ()
    density: float = 1.0

    def __post_init__(self):
        country = country_code(self.country)
        object.__setattr__(self, "country", country)
        if self.admin1:
            object.__setattr__(self, "admin1", admin1_name(country, self.admin1))
        if self.admin2:
            object.__setattr__(self, "admin2", admin2_name(self.admin2))
        if not 0 <= self.density <= 1 or (self.start_year is not None
                and self.end_year is not None and self.start_year > self.end_year):
            raise ValueError("Coverage requires density 0–1 and ordered years.")


def coverage_overlap(coverage: Coverage, presence):
    """Return intersection years and geographic fit, or None if incompatible."""
    place = presence.place
    if not place.country or coverage.country not in ("*", place.country):
        return None
    weight = 1.0
    for field in ("admin1", "admin2"):
        expected, actual = getattr(coverage, field), getattr(place, field)
        if expected and actual and expected != actual:
            return None
        if expected and not actual:
            weight *= 0.35
    lo, hi = presence.start_year, presence.end_year
    if lo is None or hi is None:
        return None if coverage.start_year is not None or coverage.end_year is not None else (
            None, None, weight
        )
    lo = max(lo, coverage.start_year) if coverage.start_year is not None else lo
    hi = min(hi, coverage.end_year) if coverage.end_year is not None else hi
    return (lo, hi, weight) if lo <= hi else None


def best_coverage(coverages, presences):
    """Find strongest supported overlap without rewarding repeated records."""
    best = (0.0, None, None)
    for presence in presences:
        for coverage in coverages:
            if overlap := coverage_overlap(coverage, presence):
                lo, hi, geography = overlap
                time = ((hi - lo + 1) / (presence.end_year - presence.start_year + 1)
                        if lo is not None else 0.35)
                score = time * geography * coverage.density * presence.confidence
                if score > best[0]:
                    best = score, coverage, presence
    return best


def coverage_fit(coverages, presences) -> float:
    return best_coverage(tuple(coverages), presences)[0]
