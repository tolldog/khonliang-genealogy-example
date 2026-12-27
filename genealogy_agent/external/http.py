"""Shared JSON transport with per-client pacing and opt-in public response caching."""

import hashlib
import json
import math
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urlencode

import requests

DEFAULT_USER_AGENT = (
    "khonliang-genealogy/0.1 (+https://github.com/tolldog/khonliang-genealogy-example)"
)


class RateLimited(RuntimeError):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__(f"External API rate limited; retry after {retry_after}s")


class RetryableRequestError(requests.RequestException):
    """A sanitized network failure that may succeed on retry."""


class RetryableHTTPError(requests.HTTPError, RetryableRequestError):
    """An HTTP server failure that may succeed on retry."""


class PoliteClient:
    def __init__(
        self,
        base_url: str,
        min_interval_s: float,
        user_agent: str = DEFAULT_USER_AGENT,
        cache_dir: str | Path | None = None,
        timeout: float = 20,
        *,
        cache_ttl_s: float = 3600,
        retry_after_floor_s: int = 0,
        retry_after_cap_s: int | None = 3600,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        session: requests.Session | None = None,
    ):
        self.base_url = base_url
        self.min_interval_s = min_interval_s
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self.cache_ttl_s = cache_ttl_s
        self.timeout = timeout
        self.retry_after_floor_s = retry_after_floor_s
        self.retry_after_cap_s = retry_after_cap_s
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._session = requests.Session() if session is None else session
        self._user_agent = user_agent
        self._lock = Lock()
        self._next_request = float("-inf")
        self._retry_at = float("-inf")

    def _retry_after(self, value: str) -> int:
        try:
            delay = int(value)
        except ValueError:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = math.ceil(date.timestamp() - self._wall_clock())
            except (ValueError, OverflowError):
                delay = math.ceil(self.min_interval_s)
        delay = max(self.retry_after_floor_s, delay)
        return delay if self.retry_after_cap_s is None else min(self.retry_after_cap_s, delay)

    def get_json(
        self,
        params: Mapping[str, Any] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        cache_ttl_s: float | None = None,
        body: Mapping[str, Any] | None = None,
        decode: Callable[[requests.Response], Any] | None = None,
    ) -> Any:
        """Read an API response; optional search POST and alternate decoder do not cache."""
        ttl = self.cache_ttl_s if cache_ttl_s is None else cache_ttl_s
        cache_path = None
        use_cache = body is None and decode is None and not headers and ttl > 0
        if self.cache_dir is not None and use_cache:
            query = urlencode(sorted((params or {}).items()), doseq=True)
            digest = hashlib.sha256(f"{self.base_url}\n{query}".encode()).hexdigest()
            cache_path = self.cache_dir / f"{digest}.json"

        with self._lock:
            if cache_path is not None:
                try:
                    saved_at, data = json.loads(cache_path.read_text(encoding="utf-8"))
                    if 0 <= self._wall_clock() - saved_at < ttl:
                        return data
                except (FileNotFoundError, ValueError, TypeError):
                    pass

            now = self._clock()
            if now < self._retry_at:
                raise RateLimited(math.ceil(self._retry_at - now))
            if now < self._next_request:
                self._sleep(self._next_request - now)
            self._next_request = self._clock() + self.min_interval_s
            try:
                send = self._session.get if body is None else self._session.post
                response = send(
                    self.base_url,
                    **({} if body is None else {"json": body}),
                    params=params,
                    headers={"User-Agent": self._user_agent, **(headers or {})},
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError):
                raise RetryableRequestError("External API connection or timeout failure") from None
            except requests.RequestException:
                # Requests exceptions can contain the full query string.
                raise requests.RequestException("External API request failed") from None

            status = response.status_code
            if status == 429:
                retry_after = self._retry_after(response.headers.get("Retry-After", ""))
                self._retry_at = self._clock() + retry_after
                raise RateLimited(retry_after)
            if not 200 <= status < 300:
                error = RetryableHTTPError if 500 <= status < 600 else requests.HTTPError
                raise error(f"External API returned HTTP {status}")
            data = response.json() if decode is None else decode(response)
            if cache_path is not None:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    dir=cache_path.parent, mode="w", encoding="utf-8", delete=False
                ) as cache_file:
                    temp_path = Path(cache_file.name)
                    try:
                        json.dump([self._wall_clock(), data], cache_file)
                        cache_file.close()
                        temp_path.replace(cache_path)
                    finally:
                        temp_path.unlink(missing_ok=True)
            return data
