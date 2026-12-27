import asyncio
import gzip
import json
from http.client import HTTPConnection
from socket import socket
from types import SimpleNamespace

import pytest

from genealogy_agent import spacetime_server


@pytest.fixture
def visualizer(monkeypatch, tmp_path):
    web_root = tmp_path / "spacetime"
    web_root.mkdir()
    (web_root / "index.html").write_text("<title>Hawthorn atlas</title>")
    (web_root / "app.css").write_text("body { color: green; }")
    (web_root / "assets").mkdir()
    (tmp_path / "outside.html").write_text("Outside the static root")
    (web_root / "symlink.html").symlink_to(tmp_path / "outside.html")
    monkeypatch.setattr(spacetime_server, "_WEB_ROOT", web_root)

    def layers(
        workflow,
        *,
        root,
        start,
        end,
        include_inferred,
        min_confidence,
        include_private,
        group_mode,
        max_distance,
    ):
        if root not in {None, "@I1@"}:
            raise KeyError(root)
        return {
            "tree": workflow.tree_name,
            "args": [
                root,
                start,
                end,
                include_inferred,
                min_confidence,
                include_private,
                group_mode,
                max_distance,
            ],
        }

    def person(workflow, xref, *, include_private=False):
        if xref != "@I1@":
            raise KeyError(xref)
        return {"xref": xref, "name": "Ada Hawthorn", "private": include_private}

    def search(workflow, query, limit=20, *, include_private=False):
        matches = [
            {"name": name, "private": include_private}
            for name in ("Ada Hawthorn", "Owen Hawthorn")
            if query.casefold() in name.casefold()
        ]
        return matches[:limit]

    monkeypatch.setattr(spacetime_server, "build_layers", layers)
    monkeypatch.setattr(spacetime_server, "person_detail", person)
    monkeypatch.setattr(spacetime_server, "search_roots", search)
    current = [SimpleNamespace(tree_name="hawthorn")]
    server = spacetime_server.start_visualizer(
        lambda: current[0],
        {"visualizer": {"host": "127.0.0.1", "port": 0}},
    )
    try:
        yield server, current
    finally:
        server.shutdown()
        server.server_close()


def request(server, path, **headers):
    connection = HTTPConnection(*server.server_address, timeout=2)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, response.headers, response.read()
    finally:
        connection.close()


def test_redirect_and_static_assets(visualizer):
    server, _ = visualizer
    status, headers, _ = request(server, "/")
    assert status == 302
    assert headers["Location"] == "/spacetime/"
    status, headers, body = request(server, "/spacetime/")
    assert (status, headers.get_content_type(), body) == (
        200,
        "text/html",
        b"<title>Hawthorn atlas</title>",
    )
    status, headers, body = request(server, "/spacetime/app.css")
    assert headers["Cache-Control"] == "no-cache"
    assert (status, headers.get_content_type(), body) == (
        200,
        "text/css",
        b"body { color: green; }",
    )


def test_layers_defaults_and_query_parameters(visualizer):
    server, _ = visualizer
    status, headers, body = request(server, "/api/spacetime/layers?root=&start=&end=")
    assert status == 200
    assert headers.get_content_type() == "application/json"
    assert headers["Cache-Control"] == "no-store"
    assert json.loads(body) == {
        "tree": "hawthorn",
        "args": [None, None, None, True, 0.0, False, "lines", 6],
    }
    status, _, body = request(
        server,
        "/api/spacetime/layers?root=%40I1%40&start=1740&end=1790"
        "&inferred=0&min_confidence=0.6&private=1&groups=community&distance_max=2",
    )
    assert status == 200
    assert json.loads(body)["args"] == ["@I1@", 1740, 1790, False, 0.6, True, "community", 2]
    status, _, _ = request(server, "/api/spacetime/layers?groups=everyone")
    assert status == 400


@pytest.mark.parametrize("distance_max", ["11", "-1", "2.5", ""])
def test_invalid_distance_limit(visualizer, distance_max):
    server, _ = visualizer
    status, _, _ = request(server, f"/api/spacetime/layers?distance_max={distance_max}")
    assert status == 400


def test_person_and_search(visualizer):
    server, _ = visualizer
    status, _, body = request(server, "/api/spacetime/person?xref=%40I1%40")
    assert status == 200
    assert json.loads(body) == {"xref": "@I1@", "name": "Ada Hawthorn", "private": False}
    status, _, body = request(server, "/api/spacetime/search?q=Hawthorn&limit=1")
    assert status == 200
    assert json.loads(body) == [{"name": "Ada Hawthorn", "private": False}]
    # Loopback client of a loopback server may request private people on every route.
    status, _, body = request(server, "/api/spacetime/person?xref=%40I1%40&private=1")
    assert json.loads(body)["private"] is True
    status, _, body = request(server, "/api/spacetime/search?q=Hawthorn&limit=1&private=1")
    assert json.loads(body) == [{"name": "Ada Hawthorn", "private": True}]


def test_health_sees_current_workflow(visualizer):
    server, current = visualizer
    status, _, body = request(server, "/api/spacetime/health")
    assert status == 200
    assert json.loads(body) == {"ok": True, "tree": "hawthorn"}
    current[0] = SimpleNamespace(tree_name="elderberry")
    status, _, body = request(server, "/api/spacetime/health")
    assert status == 200
    assert json.loads(body) == {"ok": True, "tree": "elderberry"}


@pytest.mark.parametrize(
    ("accept_encoding", "compressed"),
    [
        ("br, GZIP;q=0.5", True),
        ("*", True),
        ("gzip;q=0,*;q=1", False),
    ],
)
def test_gzip_negotiation(visualizer, accept_encoding, compressed):
    server, _ = visualizer
    status, headers, body = request(
        server,
        "/api/spacetime/health",
        **{"Accept-Encoding": accept_encoding},
    )
    assert status == 200
    assert headers["Vary"] == "Accept-Encoding"
    assert int(headers["Content-Length"]) == len(body)
    assert headers["Content-Encoding"] == ("gzip" if compressed else None)
    assert json.loads(gzip.decompress(body) if compressed else body)["tree"] == "hawthorn"


@pytest.mark.parametrize(
    "path",
    [
        "layers?start=soon",
        "layers?end=1782.5",
        "layers?start=1900&end=1800",
        "layers?min_confidence=nan",
        "layers?inferred=yes",
        "person",
        "search?limit=-1",
    ],
)
def test_bad_parameters(visualizer, path):
    server, _ = visualizer
    status, headers, _ = request(server, f"/api/spacetime/{path}")
    assert status == 400
    assert headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("path", ["person?xref=%40I9%40", "layers?root=%40I9%40", "other"])
def test_api_not_found(visualizer, path):
    server, _ = visualizer
    status, headers, _ = request(server, f"/api/spacetime/{path}")
    assert status == 404
    assert headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        "/elsewhere",
        "/spacetime/missing",
        "/spacetime/assets/",
        "/spacetime/symlink.html",
        "/spacetime/%2e%2e/outside.html",
    ],
)
def test_static_not_found(visualizer, path):
    server, _ = visualizer
    assert request(server, path)[0] == 404


def test_ephemeral_server_stops():
    server = spacetime_server.start_visualizer(
        lambda: SimpleNamespace(tree_name="hawthorn"),
        {"visualizer": {"port": 0}},
    )
    try:
        assert server.server_address[1] > 0
        assert request(server, "/api/spacetime/health")[0] == 200
    finally:
        server.shutdown()
        server.server_close()
    assert server.socket.fileno() == -1
    with pytest.raises(ConnectionRefusedError):
        request(server, "/api/spacetime/health")


def test_agent_starts_when_visualizer_port_is_occupied(monkeypatch, caplog):
    from genealogy_agent import bus_agent

    started = []

    async def start_bus(agent):
        started.append(agent)

    monkeypatch.setattr(bus_agent.BaseAgent, "start", start_bus)
    agent = bus_agent.GenealogyAgent.__new__(bus_agent.GenealogyAgent)
    with socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        host, port = listener.getsockname()
        agent._config = {"visualizer": {"enabled": True, "host": host, "port": port}}
        asyncio.run(agent.start())

    assert started == [agent]
    assert "Space-time visualizer failed to start; continuing without it" in caplog.text
