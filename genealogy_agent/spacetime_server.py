"""Serve the local space-time visualizer without running queries on the bus loop."""

import gzip
import json
import logging
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, unquote, urlsplit

from genealogy_agent.spacetime import build_layers, person_detail, search_roots


log = logging.getLogger(__name__)
_WEB_ROOT = Path(__file__).resolve().parent / "web" / "spacetime"
_API = "/api/spacetime/"


def _accepts_gzip(headers):
    qualities = {}
    for header in headers.get_all("Accept-Encoding", []):
        for entry in header.split(","):
            coding, *params = entry.split(";")
            quality = 1.0
            for param in params:
                name, _, value = param.partition("=")
                if name.strip().lower() == "q":
                    try:
                        quality = float(value)
                    except ValueError:
                        quality = 0.0
            qualities[coding.strip().lower()] = quality
    return 0 < qualities.get("gzip", qualities.get("*", 0)) <= 1


def _optional_year(value):
    return int(value) if value else None


def _flag(value):
    if value not in {"0", "1"}:
        raise ValueError("Expected a flag of 0 or 1")
    return value == "1"


def start_visualizer(workflow_factory, config):
    """Start serving in a daemon thread. The caller owns shutdown and server_close."""
    settings = config.get("visualizer", {})
    web_root = _WEB_ROOT.resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            # Request URLs can contain names and record identifiers.
            pass

        def _send(self, status, body, content_type, *, api=False):
            compressed = bool(body) and _accepts_gzip(self.headers)
            if compressed:
                body = gzip.compress(body, mtime=0)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Vary", "Accept-Encoding")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            # Static assets revalidate on every load so a deploy is picked up immediately.
            self.send_header("Cache-Control", "no-store" if api else "no-cache")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload).encode(), "application/json", api=True)

        def _static(self, path):
            relative = unquote(path.removeprefix("/spacetime/")) or "index.html"
            try:
                candidate = (web_root / relative).resolve()
                if not candidate.is_relative_to(web_root) or ".." in Path(relative).parts:
                    raise ValueError("Invalid static path")
                if not candidate.is_file():
                    raise FileNotFoundError
                body = candidate.read_bytes()
            except (OSError, RuntimeError, ValueError):
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return
            content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            self._send(200, body, content_type)

        def _api(self, route, query):
            params = parse_qs(query, keep_blank_values=True)

            def param(name, default=""):
                return params.get(name, [default])[0]

            try:
                if route == "layers":
                    start = _optional_year(param("start"))
                    end = _optional_year(param("end"))
                    if start is not None and end is not None and start > end:
                        raise ValueError("Invalid year range")
                    confidence = float(param("min_confidence") or "0")
                    if not 0 <= confidence <= 1:
                        raise ValueError("Invalid confidence")
                    inferred = _flag(param("inferred", "1"))
                    max_distance = int(param("distance_max", "6"))
                    if not 0 <= max_distance <= 10:
                        raise ValueError("Invalid relationship distance")
                    group_mode = param("groups", "lines")
                    if group_mode not in ("lines", "community"):
                        raise ValueError("Invalid group mode")
                elif route == "person":
                    xref = param("xref").strip()
                    if not xref:
                        raise ValueError("Missing xref")
                elif route == "search":
                    limit = int(param("limit", "20"))
                    if limit < 1:
                        raise ValueError("Invalid search limit")
                elif route != "health":
                    self._json(404, {"error": "Not found"})
                    return
                private = _flag(param("private", "0"))
            except ValueError:
                self._json(400, {"error": "Invalid query parameters"})
                return

            # Private people are only ever served to a loopback client of a loopback server.
            include_private = (
                private
                and ip_address(self.server.server_address[0]).is_loopback
                and ip_address(self.client_address[0]).is_loopback
            )
            try:
                workflow = workflow_factory()
                if route == "layers":
                    payload = build_layers(
                        workflow,
                        root=param("root") or None,
                        start=start,
                        end=end,
                        include_inferred=inferred,
                        min_confidence=confidence,
                        include_private=include_private,
                        group_mode=group_mode,
                        max_distance=max_distance,
                    )
                elif route == "person":
                    payload = person_detail(workflow, xref, include_private=include_private)
                elif route == "search":
                    payload = search_roots(
                        workflow, param("q"), limit=limit, include_private=include_private
                    )
                else:
                    payload = {"ok": True, "tree": workflow.tree_name}
            except KeyError:
                if route in {"person", "layers"}:
                    self._json(404, {"error": "Unknown person"})
                    return
                raise
            self._json(200, payload)

        def do_GET(self):
            try:
                target = urlsplit(self.path)
            except ValueError:
                self._send(400, b"Invalid request target", "text/plain; charset=utf-8")
                return
            if target.path == "/":
                self.send_response(302)
                self.send_header("Location", "/spacetime/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif target.path.startswith("/spacetime/"):
                self._static(target.path)
            elif target.path == "/api" or target.path.startswith("/api/"):
                self._api(target.path.removeprefix(_API), target.query)
            else:
                self._send(404, b"Not found", "text/plain; charset=utf-8")

    server = ThreadingHTTPServer(
        (settings.get("host", "127.0.0.1"), settings.get("port", 8796)),
        Handler,
    )
    try:
        Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="genealogy-spacetime",
            daemon=True,
        ).start()
    except RuntimeError:
        server.server_close()
        raise
    log.info("Space-time visualizer listening on %s:%s", *server.server_address)
    return server
