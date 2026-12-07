"""Tiny HTTP layer (stdlib urllib) with an injectable fetcher, so every source is testable offline."""
import json
import urllib.parse
import urllib.request

USER_AGENT = "coldstart-sourcer/0.1 (personal job search)"


class HTTPError(Exception):
    def __init__(self, url, status, body=""):
        super().__init__(f"{status} from {url}")
        self.url, self.status, self.body = url, status, body


class Fetcher:
    """get_json / get_text / post_json over urllib. Tests pass a FakeFetcher with the same methods."""

    def __init__(self, timeout=20):
        self.timeout = timeout
        self.calls = []

    def _open(self, req):
        self.calls.append(req.full_url)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise HTTPError(req.full_url, e.code, e.read().decode("utf-8", errors="replace")[:500]) from e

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
