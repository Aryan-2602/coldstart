"""Tiny HTTP layer (stdlib urllib) with an injectable fetcher, so every source is testable offline.

Every request has an 8s connect/read timeout (a stalled TLS handshake included: it's a socket read) and
one retry on network errors, timeouts and 429/5xx. 4xx answers are final."""
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "coldstart-sourcer/0.1 (personal job search)"
TIMEOUT = 8.0


class HTTPError(Exception):
    def __init__(self, url, status, body=""):
        super().__init__(f"{status} from {url}")
        self.url, self.status, self.body = url, status, body


class NetworkError(OSError):
    """Timed out or couldn't connect, after the retry."""

    def __init__(self, url, cause):
        super().__init__(f"{type(cause).__name__} for {url}: {cause}")
        self.url, self.cause = url, cause


class Fetcher:
    """get_json / get_text / post_json over urllib. Tests pass a fake with the same methods."""

    def __init__(self, timeout=TIMEOUT, retries=1, sleep=time.sleep):
        self.timeout, self.retries, self.sleep = timeout, retries, sleep
        self.calls = []

    def _open(self, req):
        self.calls.append(req.full_url)
        for i in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return r.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and i < self.retries:
                    self.sleep(1.0)
                    continue
                raise HTTPError(req.full_url, e.code, e.read().decode("utf-8", errors="replace")[:500]) from e
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
                if i < self.retries:
                    self.sleep(0.5)
                    continue
                raise NetworkError(req.full_url, e) from e

    def get_text(self, url, params=None, headers=None):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        return self._open(urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})}))

    def get_json(self, url, params=None, headers=None):
        return json.loads(self.get_text(url, params, headers))

    def post_json(self, url, body, headers=None):
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"User-Agent": USER_AGENT, "Content-Type": "application/json",
                                              "Accept": "application/json", **(headers or {})})
        return json.loads(self._open(req))
