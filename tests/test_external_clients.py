import json

import pytest
import requests

from genealogy_agent.engines.wikitree import WikiTreeClient as LegacyWikiTreeClient
from genealogy_agent.external.http import PoliteClient, RateLimited
from genealogy_agent.external.loc_newspapers import LocNewspapersClient
from genealogy_agent.external.nara import MissingCredentials, NaraClient
from genealogy_agent.external.wikitree import WikiTreeClient
from genealogy_agent.gedcom_parser import Person


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def http(monkeypatch):
    calls, replies = [], []

    def get(_session, url, **kwargs):
        calls.append((url, kwargs))
        return replies.pop(0)

    monkeypatch.setattr(requests.Session, "get", get)
    return calls, replies


def reply(payload=None, status=200, **headers):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response.encoding = "utf-8"
    response._content = json.dumps(payload).encode("utf-8")
    return response


def test_polite_client_paces_network_calls_and_expires_cache(http, tmp_path):
    calls, replies = http
    replies.extend(reply(payload) for payload in ({"id": 1}, {"id": 2}, {"id": 3}))
    clock = FakeClock()
    client = PoliteClient(
        "https://example.test/", 3, cache_dir=tmp_path, cache_ttl_s=10,
        clock=clock, wall_clock=clock, sleep=clock.sleep,
    )
    assert client.get_json({"q": "alpha", "c": 1}) == {"id": 1}
    assert client.get_json({"c": 1, "q": "alpha"}) == {"id": 1}
    assert len(calls) == 1
    assert clock.now == 0
    assert client.get_json({"q": "beta"}) == {"id": 2}
    assert clock.now == 3
    clock.sleep(8)
    assert client.get_json({"q": "alpha", "c": 1}) == {"id": 3}
    assert clock.now == 11
    assert len(calls) == 3


@pytest.mark.parametrize("retry_after", ["120", "Thu, 01 Jan 1970 00:02:00 GMT"])
def test_rate_limit_cooldown_honors_retry_after_up_to_cap(http, retry_after):
    calls, replies = http
    replies.extend([reply(status=429, **{"Retry-After": retry_after}), reply({"ok": True})])
    clock = FakeClock()
    client = PoliteClient(
        "https://example.test/", 1, retry_after_cap_s=60,
        clock=clock, wall_clock=clock, sleep=clock.sleep,
    )
    with pytest.raises(RateLimited) as error:
        client.get_json()
    assert error.value.retry_after == 60
    clock.sleep(25)
    with pytest.raises(RateLimited) as error:
        client.get_json()
    assert error.value.retry_after == 35
    assert len(calls) == 1
    clock.sleep(35)
    assert client.get_json() == {"ok": True}


def test_polite_http_error_does_not_include_query_credentials(http):
    _, replies = http
    replies.append(reply(status=403))
    client = PoliteClient("https://example.test/", 1)
    with pytest.raises(requests.HTTPError, match=r"^External API returned HTTP 403$"):
        client.get_json({"key": "synthetic-one", "api_key": "synthetic-two"})


def test_wikitree_get_person_uses_profile_and_converts_to_evidence(http):
    calls, replies = http
    profile = {
        "Id": 42, "Name": "Example-42", "FirstName": "Delta", "LastNameAtBirth": "Example",
        "BirthDate": "1842-00-00", "BirthLocation": "Test County", "DeathDate": "0000-00-00",
    }
    replies.append(reply([{"status": 0, "profile": profile}]))
    client = WikiTreeClient()
    retrieved = client.get_person("Example-42")
    assert calls[0][0] == "https://api.wikitree.com/api.php"
    assert calls[0][1]["params"]["appId"] == "khonliang-genealogy"
    assert retrieved == profile
    person = Person("@I1@", "Delta", "Example", birth_date="ABT 1841", death_date="1920")
    comparison = client.compare_with_person(retrieved, person)
    assert comparison == {
        "name_match": True, "birth_year_match": False, "death_year_match": None,
        "signals": ["name_match: agree", "birth_year_match: conflict"],
    }
    hit, = client.to_hits([retrieved, {"Id": 43}])
    assert hit.to_evidence((person.xref,), "Synthetic tree") == {
        "kind": "tree_profile", "title": "Delta Example", "system": "wikitree",
        "external_id": "Example-42", "url": "https://www.wikitree.com/wiki/Example-42",
        "date": "1842-00-00", "place": "Test County", "text": "", "snippet": "",
        "persons": ("@I1@",), "tree_name": "Synthetic tree", "metadata": profile,
    }


def test_wikitree_search_and_ancestors_read_documented_responses(http):
    calls, replies = http
    matches = [{"Name": "Example-42"}]
    ancestors = [{"Name": "Example-41"}]
    replies.extend([reply([{"matches": matches}]), reply([{"ancestors": ancestors}])])
    clock = FakeClock()
    client = WikiTreeClient(PoliteClient(
        "https://api.wikitree.com/api.php", 1, clock=clock, sleep=clock.sleep,
    ))
    assert client.search_person("Delta", "Example", 1842, 1912) == matches
    search = calls[0][1]["params"]
    assert [search[k] for k in ("action", "FirstName", "LastName", "BirthDate", "DeathDate")] == [
        "searchPerson", "Delta", "Example", "1842-00-00", "1912-00-00",
    ]
    assert client.get_ancestors("Example-42", 2) == ancestors
    assert calls[1][1]["params"]["depth"] == 2


def test_legacy_wikitree_reads_profile_and_requests_wiki_biography(monkeypatch):
    calls = []
    profile = {"Name": "Example-42"}

    def post(_session, url, *, data, timeout):
        calls.append(data)
        return reply([{"profile": profile}])

    monkeypatch.setattr(requests.Session, "post", post)
    client = LegacyWikiTreeClient()
    assert client.get_person("Example-42") == profile
    assert client.get_profile("Example-42") == profile
    assert calls[-1]["bioFormat"] == "wiki"


def test_loc_search_uses_date_range_and_maps_paginated_results(http):
    calls, replies = http
    first_id = "https://www.loc.gov/resource/sn00000001/1900-10-05/ed-1/"
    second_id = "https://www.loc.gov/resource/sn00000001/1900-10-06/ed-1/"
    first = {
        "id": first_id, "title": "Example Daily", "date": "1900-10-05",
        "location": ["test county", "vermont"], "description": ["A synthetic notice"],
    }
    replies.extend([
        reply({"results": [first], "pagination": {"next": "next page"}}),
        reply({"results": [first, {"id": second_id, "ocr": "OCR excerpt"}]}),
    ])
    clock = FakeClock()
    client = LocNewspapersClient(PoliteClient(
        "https://www.loc.gov/collections/chronicling-america/", 3.5,
        clock=clock, sleep=clock.sleep,
    ))
    first_hit, second_hit = client.search("Delta Example", "Test County", 1890, 1910, limit=2)
    assert calls[0][1]["params"] == {
        "fo": "json", "at": "results,pagination", "q": '"Delta Example" Test County',
        "dates": "1890/1910", "c": 2, "sp": 1,
    }
    assert calls[1][1]["params"]["sp"] == 2
    assert (first_hit.system, first_hit.kind, first_hit.external_id, first_hit.url) == (
        "loc", "newspaper", first_id, first_id,
    )
    assert (first_hit.title, first_hit.date, first_hit.place, first_hit.snippet) == (
        "Example Daily", "1900-10-05", "test county; vermont", "A synthetic notice",
    )
    assert (second_hit.external_id, second_hit.snippet) == (second_id, "OCR excerpt")


def test_loc_rate_limit_backs_off_an_hour_even_with_short_retry_after(http):
    calls, replies = http
    replies.append(reply(status=429, **{"Retry-After": "5"}))
    client = LocNewspapersClient()
    with pytest.raises(RateLimited) as error:
        client.search("Delta Example")
    assert error.value.retry_after == 3600
    with pytest.raises(RateLimited):
        client.search("Different Example")
    assert len(calls) == 1


def test_nara_checks_key_at_call_time_and_sends_only_header(http, monkeypatch, tmp_path):
    calls, replies = http
    monkeypatch.delenv("NARA_API_KEY", raising=False)
    client = NaraClient(PoliteClient(
        "https://catalog.archives.gov/api/v2/records/search", 0, cache_dir=tmp_path,
    ))
    with pytest.raises(MissingCredentials, match="NARA_API_KEY"):
        client.search("Example County")
    assert not calls
    monkeypatch.setenv("NARA_API_KEY", "synthetic-catalog-key")
    replies.append(reply({"body": {"hits": {"hits": [
        {"_source": {"record": {"naId": 1234, "title": "Example County records"}}},
    ]}}}))
    hit, = client.search("Example County", limit=3)
    url, request = calls[0]
    assert url == "https://catalog.archives.gov/api/v2/records/search"
    assert request["params"] == {"q": "Example County", "limit": 3}
    assert request["headers"]["x-api-key"] == "synthetic-catalog-key"
    assert not request["allow_redirects"]
    assert (hit.kind, hit.external_id, hit.title, hit.url) == (
        "catalog", "1234", "Example County records", "https://catalog.archives.gov/id/1234",
    )
    assert hit.metadata["transient"] is True
    assert "not endorsed or certified" in hit.metadata["attribution"]
    assert not list(tmp_path.iterdir())
