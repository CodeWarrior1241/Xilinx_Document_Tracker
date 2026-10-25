"""A polite HTTP client: per-host rate limits, retries with backoff, an honest User-Agent, and
the cookies from `geller login` when present."""

from __future__ import annotations

import json
import random
import threading
import time
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from .config import Config

RETRY_STATUS = {429, 500, 502, 503, 504}


class HttpError(RuntimeError):
    def __init__(self, url: str, status: int | None, msg: str):
        super().__init__(f"{status or 'network'} {url}: {msg}")
        self.url = url
        self.status = status


class RateLimiter:
    def __init__(self, per_sec: float):
        self.interval = 1.0 / per_sec if per_sec > 0 else 0.0
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next)
            self.next = slot + self.interval
        if slot > now:
            time.sleep(slot - now)


class Http:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": cfg.user_agent(),
            "Accept-Language": "en-US,en;q=0.8",
        })
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self.s.mount("https://", adapter)
        self.s.mount("http://", adapter)
        self.limits: dict[str, RateLimiter] = {}
        self._rates = {
            "download.amd.com": float(cfg["docs"]["rate_per_sec"]),
            urlparse(cfg["docnav"]["catalog_host"]).hostname: 1.0,
            urlparse(cfg["portal"]["base_url"]).hostname: float(cfg["portal"]["rate_per_sec"]),
            urlparse(cfg["wiki"]["base_url"]).hostname: float(cfg["wiki"]["rate_per_sec"]),
            urlparse(cfg["answers"]["base_url"]).hostname: 2.0,
        }
        self._load_cookies()

    def _load_cookies(self) -> None:
        path = self.cfg.auth_path
        if not path.exists():
            return
        try:
            state = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        for c in state.get("cookies", []):
            self.s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))

    def _limiter(self, host: str) -> RateLimiter:
        if host not in self.limits:
            self.limits[host] = RateLimiter(self._rates.get(host, 2.0))
        return self.limits[host]

    def request(self, method: str, url: str, *, json_body: dict | None = None, headers: dict | None = None,
                timeout: float = 60, retries: int = 4, stream: bool = False) -> requests.Response:
        """Rate-limited request with retries. Returns any non-error response, including 304."""
        host = urlparse(url).hostname or ""
        delay = 2.0
        last: str = ""
        for attempt in range(retries + 1):
            self._limiter(host).wait()
            try:
                r = self.s.request(method, url, json=json_body, headers=headers, timeout=timeout, stream=stream)
            except (requests.ConnectionError, requests.Timeout) as e:
                last = str(e)
                if attempt == retries:
                    raise HttpError(url, None, last) from e
            else:
                if r.status_code not in RETRY_STATUS:
                    if r.status_code >= 400:
                        raise HttpError(url, r.status_code, r.text[:200].strip())
                    return r
                last = f"HTTP {r.status_code}"
                if attempt == retries:
                    raise HttpError(url, r.status_code, last)
                ra = r.headers.get("Retry-After")
                if ra and ra.isdigit():
                    delay = max(delay, float(ra))
            time.sleep(delay + random.uniform(0, delay / 4))
            delay = min(delay * 2, 120)
        raise HttpError(url, None, last)

    def get_json(self, url: str, **kw):
        return self.request("GET", url, **kw).json()

    def post_json(self, url: str, body: dict, **kw):
        return self.request("POST", url, json_body=body, **kw).json()

    def get_text(self, url: str, **kw) -> str:
        r = self.request("GET", url, **kw)
        # requests assumes ISO-8859-1 for text/* without a charset; AMD's topic HTML is UTF-8.
        if "charset" not in r.headers.get("Content-Type", "").lower():
            r.encoding = "utf-8"
        return r.text

    @staticmethod
    def _read(r: requests.Response, url: str, max_bytes: int | None) -> bytes:
        chunks, total = [], 0
        for chunk in r.iter_content(65536):
            total += len(chunk)
            if max_bytes and total > max_bytes:
                r.close()
                raise HttpError(url, r.status_code, f"larger than {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    def get_bytes(self, url: str, max_bytes: int | None = None, **kw) -> bytes:
        return self._read(self.request("GET", url, stream=True, **kw), url, max_bytes)

    def fetch_file(self, url: str, max_bytes: int | None = None, etag: str | None = None,
                   last_modified: str | None = None, timeout: float = 300):
        """Conditional GET. Returns (status, bytes or None on 304, response headers)."""
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        r = self.request("GET", url, headers=headers or None, stream=True, timeout=timeout)
        if r.status_code == 304:
            r.close()
            return 304, None, r.headers
        return r.status_code, self._read(r, url, max_bytes), r.headers
