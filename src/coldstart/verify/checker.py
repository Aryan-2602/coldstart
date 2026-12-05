#!/usr/bin/env python3
"""coldstart.verify: free pre-send gate for outreach addresses.

Tier 1 (always runs, fully offline): syntax, typo'd domains, disposable domains,
  role-address flag, suppression list (past bounces), already-contacted check.
Tier 2 (only if DNS works, e.g. on your laptop): MX lookup; dead domains are rejected.
  It is skipped automatically in sandboxes where DNS is blocked.

Verdicts: SEND / CHECK (send only if the source marked it verified) / REJECT.

Usage:
  coldstart-verify a@b.com c@d.io
  coldstart-verify --file emails.txt --suppress data/bounced.txt --sent data/sent.txt --json
"""
import argparse, json, re, sys

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$")

TYPOS = {  # common misspellings -> correct domain
    "gmial.com": "gmail.com", "gmai.com": "gmail.com", "gmail.co": "gmail.com",
    "gamil.com": "gmail.com", "gnail.com": "gmail.com", "hotmial.com": "hotmail.com",
    "outlok.com": "outlook.com", "yaho.com": "yahoo.com", "iclod.com": "icloud.com",
}
DISPOSABLE = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "temp-mail.org", "yopmail.com", "trashmail.com", "getnada.com", "sharklasers.com",
    "dispostable.com", "maildrop.cc", "throwawaymail.com",
}
ROLE_PREFIXES = {
    "careers", "jobs", "hiring", "recruiting", "talent", "hr", "hello", "hi", "info",
    "contact", "team", "admin", "support", "founders", "people",
}


def load_set(path):
    if not path:
        return set()
    with open(path) as f:
        return {l.strip().lower() for l in f if l.strip() and not l.startswith("#")}


def dns_available():
    try:
        import dns.resolver
        dns.resolver.resolve("gmail.com", "MX", lifetime=3)
        return True
    except Exception:
        return False


def mx_check(domain):
    import dns.resolver
    try:
        ans = dns.resolver.resolve(domain, "MX", lifetime=5)
        hosts = sorted((r.preference, str(r.exchange).rstrip(".")) for r in ans)
        return "ok", [h for _, h in hosts]
    except dns.resolver.NXDOMAIN:
        return "no_domain", []
    except dns.resolver.NoAnswer:
        try:  # RFC 5321 fallback: A record can receive mail
            dns.resolver.resolve(domain, "A", lifetime=5)
            return "a_only", []
        except Exception:
            return "no_mx", []
    except Exception as e:
        return "dns_error", [type(e).__name__]


def check(email, suppress, sent, use_dns):
    e = email.strip().lower()
    r = {"email": e, "verdict": "SEND", "reasons": [], "mx": None}
    if not EMAIL_RE.match(e) or ".." in e or e.split("@")[0].startswith("."):
        return {**r, "verdict": "REJECT", "reasons": ["bad_syntax"]}
    local, domain = e.split("@")
    if domain in TYPOS:
        return {**r, "verdict": "REJECT", "reasons": [f"typo_domain->{TYPOS[domain]}"]}
    if domain in DISPOSABLE:
        return {**r, "verdict": "REJECT", "reasons": ["disposable"]}
    if e in suppress or f"@{domain}" in suppress:
        return {**r, "verdict": "REJECT", "reasons": ["suppressed_previous_bounce"]}
    if e in sent:
        r["verdict"], r["reasons"] = "REJECT", ["already_contacted"]
        return r
    if local.split("+")[0] in ROLE_PREFIXES:
        r["reasons"].append("role_address")  # fine for job outreach, just lower reply odds
    if use_dns:
        status, hosts = mx_check(domain)
        r["mx"] = hosts[:2]
        if status in ("no_domain", "no_mx"):
            r["verdict"] = "REJECT"
            r["reasons"].append(status)
        elif status == "dns_error":
            r["verdict"] = "CHECK"
            r["reasons"].append("dns_error")
    else:
        r["reasons"].append("mx_not_checked")
    return r


def main():
    p = argparse.ArgumentParser()
    p.add_argument("emails", nargs="*")
    p.add_argument("--file")
    p.add_argument("--suppress", help="file of bounced emails or @domains")
    p.add_argument("--sent", help="file of already-contacted emails")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    emails = list(a.emails)
    if a.file:
        emails += [l.strip() for l in open(a.file) if l.strip()]
    use_dns = dns_available()
    out = [check(e, load_set(a.suppress), load_set(a.sent), use_dns) for e in emails]
    if a.json:
        print(json.dumps({"dns": use_dns, "results": out}, indent=2))
    else:
        print(f"MX lookups: {'on' if use_dns else 'off (no DNS here)'}")
        for r in out:
            print(f"{r['verdict']:7} {r['email']:35} {', '.join(r['reasons'])}")
    sys.exit(1 if any(r["verdict"] == "REJECT" for r in out) else 0)


if __name__ == "__main__":
    main()
