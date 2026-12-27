"""Bounded public archive searches: one request per queued query."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import quote, urlencode
from xml.etree import ElementTree

from ..places import Coverage
from . import ExternalHit as Hit
from .http import DEFAULT_USER_AGENT, PoliteClient
from .loc_newspapers import NEWSPAPER_API, LocNewspapersClient
from .nara import NARA_SEARCH_API, NaraClient
from .record_normalization import NORMALIZERS, NormalizedRecord

LIMIT = 15
_DUTCH_PROVINCES = (
    'Drenthe', 'Flevoland', 'Friesland', 'Gelderland', 'Groningen', 'Limburg',
    'Noord-Brabant', 'Noord-Holland', 'Overijssel', 'Utrecht', 'Zeeland', 'Zuid-Holland',
)
_US_STATES = (
    'Alabama', 'Alaska', 'Arizona', 'Arkansas', 'California', 'Colorado', 'Connecticut',
    'Delaware', 'District of Columbia', 'Florida', 'Georgia', 'Hawaii', 'Idaho', 'Illinois',
    'Indiana', 'Iowa', 'Kansas', 'Kentucky', 'Louisiana', 'Maine', 'Maryland', 'Massachusetts',
    'Michigan', 'Minnesota', 'Mississippi', 'Missouri', 'Montana', 'Nebraska', 'Nevada',
    'New Hampshire', 'New Jersey', 'New Mexico', 'New York', 'North Carolina', 'North Dakota',
    'Ohio', 'Oklahoma', 'Oregon', 'Pennsylvania', 'Rhode Island', 'South Carolina',
    'South Dakota', 'Tennessee', 'Texas', 'Utah', 'Vermont', 'Virginia', 'Washington',
    'West Virginia', 'Wisconsin', 'Wyoming',
)
_GERMAN_STATES = (
    'Baden-Württemberg', 'Bayern', 'Berlin', 'Brandenburg', 'Bremen', 'Hamburg', 'Hessen',
    'Mecklenburg-Vorpommern', 'Niedersachsen', 'Nordrhein-Westfalen', 'Rheinland-Pfalz',
    'Saarland', 'Sachsen', 'Sachsen-Anhalt', 'Schleswig-Holstein', 'Thüringen',
)
Storage = Literal['full', 'metadata', 'none']


class SourceConnector(Protocol):
    name: str
    record_types: tuple[str, ...]
    coverage: tuple[Coverage, ...]
    daily_budget: int
    min_interval_s: float
    storage: Storage

    def available(self) -> bool: ...
    def unavailable_reason(self) -> str: ...
    def search(self, query: dict) -> list[Hit]: ...
    def deep_link(self, query: dict) -> str | None: ...
    def normalize(self, raw_hit: Hit, *, normalize_place=None) -> NormalizedRecord: ...


def _phrase(text):
    return '"' + text.replace('\\', ' ').replace('"', ' ') + '"'


def _text(value):
    if isinstance(value, list):
        return '; '.join(map(str, value))
    return str(value) if value is not None else ''


def _list_values(value):
    return value if isinstance(value, list) else [value] if value else []


def _name(q):
    return q.get('variant') or q['names'][0]


def _terms(q):
    return ' '.join(filter(None, (_phrase(_name(q)), q.get('place', ''))))


def _hit(source, kind, external_id, title, url, date='', place='', metadata=None):
    return Hit(source, kind, str(external_id), _text(title) or str(external_id), _text(url),
               _text(date), _text(place), metadata=metadata or {})


def _link(url, **params):
    return f'{url}?{urlencode(params)}' if params else url


@dataclass
class Connector:
    name: str
    record_types: tuple[str, ...]
    regions: tuple[str, ...]
    years: tuple[int, int]
    daily_budget: int
    min_interval_s: float
    fetch: Callable[[dict], list[Hit]] | None = None
    storage: Storage = 'metadata'
    key: str = ''
    manual_link: Callable[[dict], str] | None = None

    @property
    def coverage(self) -> tuple[Coverage, ...]:
        subdivisions = {
            'open_archives': {'NL': _DUTCH_PROVINCES, 'BE': (), 'DE': (),
                              'FR': (), 'SR': ()},
            'loc_newspapers': {'US': _US_STATES},
            'ddb': {'DE': _GERMAN_STATES},
        }.get(self.name, {region: () for region in self.regions})
        return tuple(Coverage(country=region, admin1=area, start_year=self.years[0],
                              end_year=self.years[1], record_types=self.record_types,
                              density=0.25 if region == '*' else 1.0)
                     for region, areas in subdivisions.items() for area in areas or (None,))


    def available(self) -> bool:
        if self.fetch is None:
            return False
        if self.key == 'DELPHER_ENABLED':
            return os.getenv(self.key, '').strip().lower() in {'1', 'true', 'yes', 'on'}
        return not self.key or bool(os.getenv(self.key, '').strip())

    def unavailable_reason(self):
        if self.fetch is None:
            return 'Manual access only; no automated requests.'
        if self.key == 'DELPHER_ENABLED':
            return 'Set DELPHER_ENABLED only after the KB grants access.'
        return f'Set {self.key} to enable this source.'

    def search(self, query: dict) -> list[Hit]:
        if not self.available() or self.fetch is None:
            raise RuntimeError(self.unavailable_reason())
        return self.fetch(query)

    def deep_link(self, query: dict) -> str | None:
        return self.manual_link(query) if self.manual_link else None

    def normalize(self, raw_hit: Hit, *, normalize_place=None) -> NormalizedRecord:
        return NORMALIZERS[self.name](raw_hit, normalize_place)


def _http(url, *, floor=60, user_agent=DEFAULT_USER_AGENT):
    # The durable queue admits exactly one request for a job; never cache the response.
    return PoliteClient(url, 0, cache_ttl_s=0, retry_after_floor_s=floor,
                        retry_after_cap_s=None, user_agent=user_agent)


def _open_archives(q):
    start, end = q.get('year_from'), q.get('year_to')
    name = _name(q)
    if start and end:
        name += f' {start}-{end}'
    payload = _http('https://api.openarchieven.nl/1.1/records/search.json').get_json(dict(
        name=name, number_show=LIMIT, lang='en', country_code=q.get('country', 'NL').lower(),
        eventplace=q.get('place', '').split(',')[0]))
    hits = {}
    # A search with no matches returns {"number_found": 0} without a "docs" key.
    for row in payload['response'].get('docs', []):
        if not row.get('identifier') or not row.get('url'):
            continue
        external_id = row['identifier']
        if external_id in hits:
            if row.get('personname'):
                hits[external_id].metadata['relatives'].append(
                    {'name': row['personname'], 'role': row.get('relationtype')})
            continue
        date = row.get('eventdate') or {}
        year, month, day = (date.get(field) for field in ('year', 'month', 'day'))
        when = f'{year:04d}-{month:02d}-{day:02d}' if year and month and day else year
        hits[external_id] = _hit(
            'open_archives', 'record', external_id,
            ' — '.join(filter(None, (row.get('personname'), row.get('sourcetype')))),
            row['url'], when, row.get('eventplace'),
            row | {'country': q.get('country', 'NL'), 'relatives': row.get('relatives') or [],
                   'state': {'bhi': 'Noord-Brabant', 'geldersarchief': 'Gelderland'}.get(
                       row.get('archive_code'))})
    return list(hits.values())


class _OnePageLoc(PoliteClient):
    def get_json(self, params=None, **kwargs):
        result = super().get_json(params, **kwargs)
        result.pop('pagination', None)
        return result


def _loc(q):
    # loc.gov full-text search routinely takes 25-60 s; the queue runs in the background.
    http = _OnePageLoc(NEWSPAPER_API, 0, timeout=90, retry_after_floor_s=3600,
                       retry_after_cap_s=None)
    hits = LocNewspapersClient(http).search(_name(q), q.get('place', ''), q.get('year_from'),
                                           q.get('year_to'), LIMIT)
    states = {state.casefold(): state for state in _US_STATES}
    for hit in hits:
        for component in hit.place.replace(';', ',').split(','):
            if state := states.get(component.strip().casefold()):
                hit.metadata['state'] = state
                break
    return hits


def _archive_text_rows(hits):
    for hit in hits:
        row = hit.get('_source') or {
            key: (value[0] if value else None) if isinstance(value, list) else value
            for key, value in hit.get('fields', {}).items()
        }
        identifier = row.get('identifier') or hit.get('_id', '').split('|', 1)[0]
        if identifier:
            yield row | {'identifier': identifier}


def _archive(q):
    user_agent = f'{DEFAULT_USER_AGENT} (genealogy source queue; no model)'
    if q['record_type'] == 'book_text':
        payload = _http('https://be-api.us.archive.org/ia-pub-fts-api',
                        user_agent=user_agent).get_json(body={
                            'q': f'!L {_terms(q)}', 'size': str(LIMIT), 'from': '0',
                            'scroll': False})
        rows = _archive_text_rows(payload['hits']['hits'])
    else:
        payload = _http('https://archive.org/advancedsearch.php',
                        user_agent=user_agent).get_json({
                            'q': f'mediatype:texts AND ({_terms(q)})', 'rows': LIMIT, 'page': 1,
                            'output': 'json', 'fl[]': ['identifier', 'title', 'date', 'creator']})
        rows = payload['response']['docs']
    return [_hit('internet_archive', 'document', r['identifier'], r.get('title'),
                 f"https://archive.org/details/{quote(str(r['identifier']), safe='')}",
                 r.get('date'), metadata={'authors': _list_values(r.get('creator'))})
            for r in rows if r.get('identifier')]


def _ddb(q):
    start, end = q.get('year_from', 1671), q.get('year_to', 1950)
    payload = _http('https://api.deutsche-digitale-bibliothek.de/search/index/'
                    'newspaper-issues/select').get_json({
                        'q': f'plainpagefulltext:({_terms(q)})', 'rows': LIMIT, 'wt': 'json',
                        'fl': 'id,pagenumber,paper_title,publication_date,place_of_distribution',
                        'fq': ['type:page', f'publication_date:[{start}-01-01 TO {end}-12-31]'],
                    }, headers={'Authorization': 'OAuth oauth_consumer_key="' +
                                os.environ['DDB_API_KEY'].strip() + '"'})
    viewer = 'https://www.deutsche-digitale-bibliothek.de/newspaper/item/'
    return [_hit('ddb', 'newspaper', r['id'], r.get('paper_title'),
                 _link(viewer + quote(r['id'].split('-', 1)[0], safe=''),
                       issuepage=r.get('pagenumber', 1)), r.get('publication_date'),
                 r.get('place_of_distribution')) for r in payload['response']['docs']]


def _nara(q):
    return NaraClient(_http(NARA_SEARCH_API)).search(_terms(q), LIMIT)


def _delpher(q):
    # KB provides the authorized endpoint/usage manual upon approval.
    endpoint = os.getenv('DELPHER_SRU_URL', 'https://jsru.kb.nl/sru/sru')
    cql = _phrase(_name(q))
    if start := q.get('year_from'):
        end = q.get('year_to') or start
        cql += f' AND date within "01-01-{start} 31-12-{end}"'
    root = _http(endpoint).get_json({
        'version': '1.2', 'operation': 'searchRetrieve', 'maximumRecords': LIMIT,
        'recordSchema': 'dc', 'x-collection': 'DDD_artikel', 'query': cql,
    }, decode=lambda r: ElementTree.fromstring(r.content))
    if root.find('.//{*}diagnostic') is not None:
        raise ValueError('Delpher SRU returned a diagnostic')
    hits = []
    for row in root.findall('.//{*}recordData'):
        identifiers = [node.text for node in row.findall('.//{*}identifier') if node.text]
        url = next((value for value in identifiers if value.startswith(('http://', 'https://'))),
                   '')
        urn = next((value for value in identifiers if value.startswith('urn:')), '')
        if urn and not url:
            url = _link('https://resolver.kb.nl/resolve', urn=urn)
        if url:
            hits.append(_hit('delpher', 'newspaper', urn or url, row.findtext('.//{*}title'), url,
                             row.findtext('.//{*}date'), row.findtext('.//{*}spatial')))
    return hits


def _trove(q):
    terms = _terms(q)
    if start := q.get('year_from'):
        end = q.get('year_to') or start
        terms += f' date:[{start} TO {end}]'
    params = dict(q=terms, category='newspaper', n=LIMIT, encoding='json')
    payload = _http('https://api.trove.nla.gov.au/v3/result').get_json(
        params, headers={'X-API-KEY': os.environ['TROVE_API_KEY'].strip()})
    return [_hit('trove', 'newspaper', row['id'], row.get('heading'),
                 row.get('troveUrl') or f"https://trove.nla.gov.au/newspaper/article/{row['id']}",
                 row.get('date')) for cat in payload['category']
            for row in cat.get('records', {}).get('article', [])]


def _europeana(q):
    payload = _http('https://api.europeana.eu/record/v2/search.json').get_json(dict(
        query=_terms(q), wskey=os.environ['EUROPEANA_API_KEY'].strip(), rows=LIMIT))
    if not payload.get('success'):
        raise ValueError('Europeana reported an unsuccessful search')
    return [_hit('europeana', 'catalog', row['id'], row.get('title'),
                 f"https://www.europeana.eu/en/item{quote(row['id'], safe='/')}",
                 (row.get('year') or [''])[0], row.get('edmPlaceLabel'),
                 {'creators': _list_values(row.get('dcCreator'))})
            for row in payload.get('items', []) if row.get('id')]


def _books(q):
    params = dict(q=_terms(q), maxResults=LIMIT, printType='books')
    if key := os.getenv('GOOGLE_BOOKS_API_KEY', '').strip():
        params['key'] = key
    payload = _http('https://www.googleapis.com/books/v1/volumes').get_json(params)
    return [_hit('google_books', 'document', row['id'], info.get('title'),
                 f"https://books.google.com/books?id={quote(row['id'], safe='')}",
                 info.get('publishedDate'), metadata={'authors': info.get('authors', [])})
            for row in payload.get('items', [])
            if (info := row.get('volumeInfo')) and row.get('id')]


def connectors():
    all_years = (1, 2100)
    all_regions = ('*',)
    sources = [
        Connector('open_archives', ('civil', 'church'), ('NL', 'BE', 'DE', 'FR', 'SR'),
                  (1500, 2000), 20000, 1, _open_archives),
        Connector('loc_newspapers', ('newspaper',), ('US',), (1770, 1963), 14000, 6, _loc),
        Connector('internet_archive', ('book', 'book_text'), all_regions, all_years,
                  5000, 1, _archive),
        Connector('ddb', ('newspaper',), ('DE',), (1671, 1950), 5000, 1, _ddb, key='DDB_API_KEY'),
        Connector('nara', ('military', 'census'), ('US',), (1775, 2000),
                  250, 1, _nara, storage='none', key='NARA_API_KEY'),
        Connector('delpher', ('newspaper',), ('NL',), (1618, 1995),
                  5000, 1, _delpher, key='DELPHER_ENABLED'),
        Connector('trove', ('newspaper',), ('AU',), (1803, 1955),
                  10000, 1, _trove, key='TROVE_API_KEY'),
        Connector('europeana', ('catalog',), ('CH', 'DE', 'NL'), all_years,
                  5000, 1, _europeana, key='EUROPEANA_API_KEY'),
        Connector('google_books', ('book',), all_regions, all_years, 1000, 1, _books),
    ]
    manual = [
        ('familysearch', ('civil',), all_regions, lambda q: _link(
            'https://www.familysearch.org/en/search/record/results', **{
                'q.givenName': _name(q).rpartition(' ')[0],
                'q.surname': _name(q).rpartition(' ')[2],
            })),
        ('ancestry', ('census',), all_regions, lambda q: _link(
            'https://www.ancestry.com/search/', name=_name(q))),
        ('fold3', ('military',), ('US',), lambda q: _link(
            'https://www.fold3.com/search', keywords=_name(q))),
        ('genealogybank', ('newspaper',), ('US',), lambda q: _link(
            'https://www.genealogybank.com/explore/newspapers/all', kwinc=_name(q))),
        ('archion', ('church',), ('DE',), lambda q: 'https://www.archion.de/en/search'),
        ('findagrave', ('grave',), all_regions, lambda q: _link(
            'https://www.findagrave.com/memorial/search',
            firstname=_name(q).rpartition(' ')[0], lastname=_name(q).rpartition(' ')[2])),
    ]
    sources.extend(Connector(name, types, regions, all_years, 0, 0, manual_link=url)
                   for name, types, regions, url in manual)
    return {source.name: source for source in sources}
