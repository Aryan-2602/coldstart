"""Public job-board feeds (no keys): Greenhouse, Lever, Ashby -> Role.

  greenhouse: boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true
  lever:      api.lever.co/v0/postings/{token}?mode=json
  ashby:      api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true
"""
import re
from datetime import datetime, timezone

from .http import HTTPError
from .roles import Role, html_to_text

URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
    "lever": "https://api.lever.co/v0/postings/{token}",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{token}",
}
PARAMS = {"greenhouse": {"content": "true"}, "lever": {"mode": "json"}, "ashby": {"includeCompensation": "true"}}


def _date(v):
    if v in (None, ""):
        return ""
    if isinstance(v, (int, float)):                       # Lever: epoch milliseconds
        return datetime.fromtimestamp(v / 1000, tz=timezone.utc).date().isoformat()
    return str(v)[:10]


def greenhouse(data, company, domain=""):
    out = []
    for j in data.get("jobs") or []:
        loc = (j.get("location") or {}).get("name") or ""
        out.append(Role(company=company, title=j.get("title", "").strip(), source="ats", ats="greenhouse",
                        url=j.get("absolute_url", ""), location=loc, remote="remote" in loc.lower(),
                        description=html_to_text(j.get("content") or ""),
                        posted_at=_date(j.get("first_published") or j.get("updated_at")), domain=domain))
    return out


def lever(data, company, domain=""):
    out = []
    for j in data or []:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        parts = [j.get("descriptionPlain") or html_to_text(j.get("description") or "")]
        for lst in j.get("lists") or []:
            parts.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content') or '')}")
        parts.append(j.get("additionalPlain") or "")
        out.append(Role(company=company, title=(j.get("text") or "").strip(), source="ats", ats="lever",
                        url=j.get("hostedUrl", ""), location=loc,
                        remote=(j.get("workplaceType") == "remote") or "remote" in (loc or "").lower(),
                        description="\n".join(p for p in parts if p).strip(), posted_at=_date(j.get("createdAt")),
                        domain=domain))
    return out


def ashby(data, company, domain=""):
    out = []
    for j in data.get("jobs") or []:
        if j.get("isListed") is False:
            continue
        loc = j.get("location") or ""
        sec = ", ".join(x.get("location", "") for x in j.get("secondaryLocations") or [] if x.get("location"))
        out.append(Role(company=company, title=(j.get("title") or "").strip(), source="ats", ats="ashby",
                        url=j.get("jobUrl", ""), location=", ".join(x for x in (loc, sec) if x),
                        remote=bool(j.get("isRemote")) or "remote" in loc.lower(),
                        description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml") or ""),
                        posted_at=_date(j.get("publishedAt")), domain=domain))
    return out


NORMALIZE = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}


def fetch_board(fetch, ats, token, company, domain=""):
    data = fetch.get_json(URLS[ats].format(token=token), PARAMS[ats])
    return NORMALIZE[ats](data, company, domain)


def candidate_tokens(name, domain=""):
    """Board tokens to probe: the name without spaces/punctuation, hyphenated, and the domain's stem."""
    base = re.sub(r"\(.*?\)", "", name or "").strip().lower()
    out = [re.sub(r"[^a-z0-9]", "", base), re.sub(r"[^a-z0-9]+", "-", base).strip("-")]
    if domain:
        stem = domain.lower().removeprefix("www.").split(".")[0]
        out.append(stem)
    for suffix in ("ai", "inc", "labs", "hq"):
        out += [t[:-len(suffix)].strip("-") for t in list(out) if t.endswith(suffix) and len(t) > len(suffix) + 2]
    return [t for t in dict.fromkeys(out) if t]


def _has_jobs(ats, data):
    if ats == "lever":
        return isinstance(data, list)
    return isinstance(data, dict) and "jobs" in data


def detect_status(fetch, name, domain="", tokens=None, budget=None):
    """(ats, token, status): status 'found', 'none' (every probe answered: no board), 'error' (a probe
    timed out / failed to connect, so "no board" isn't known) or 'skipped' (the step's time budget ran out)."""
    errored = False
    for token in tokens or candidate_tokens(name, domain):
        for ats in ("greenhouse", "lever", "ashby"):
            if budget is not None and budget.expired():
                return None, None, "skipped"             # out of time: not cached, tried again next run
            try:
                data = fetch.get_json(URLS[ats].format(token=token), PARAMS[ats])
            except (HTTPError, ValueError):
                continue                                 # 404 / not JSON: no board under this token
            except OSError:
                errored = True                           # timeout, connection reset, TLS stall
                continue
            if _has_jobs(ats, data):
                return ats, token, "found"
    return None, None, ("error" if errored else "none")


def detect(fetch, name, domain="", tokens=None):
    """(ats, token) of the first public board that answers, else (None, None)."""
    ats, token, _ = detect_status(fetch, name, domain, tokens)
    return ats, token
