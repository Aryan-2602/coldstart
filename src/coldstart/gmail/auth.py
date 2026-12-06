"""OAuth for the two mailboxes (personal Gmail, USC Google Workspace).

Client (a Desktop-app OAuth client), first found wins:
  secrets/google_client_<mailbox>.json   per-mailbox, e.g. a separate project for USC
  secrets/google_client.json             shared by both mailboxes
  secrets/client_secret_*.json           a single file as downloaded from Google Cloud
Tokens: secrets/token_<mailbox>.json, chmod 600. $COLDSTART_SECRETS overrides secrets/.
"""
import os
from datetime import datetime
from pathlib import Path

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",  # drafts.create (follow-up "draft" mode)
]
COMPOSE = "https://www.googleapis.com/auth/gmail.compose"
DOCS = "https://www.googleapis.com/auth/documents"
DRIVE = "https://www.googleapis.com/auth/drive"
# `coldstart auth <mailbox> --scopes resume`: Google Docs + Drive, to copy, edit and export the resume doc
SCOPE_SETS = {"resume": [DOCS, DRIVE]}
MAILBOXES = ("personal", "usc")


class AuthError(Exception):
    """A user-facing auth problem. The CLI prints the message, never a traceback."""


def secrets_dir():
    return Path(os.environ.get("COLDSTART_SECRETS", "secrets"))


def token_path(mailbox):
    return secrets_dir() / f"token_{mailbox}.json"


def client_path(mailbox=None):
    d = secrets_dir()
    for name in ([f"google_client_{mailbox}.json"] if mailbox else []) + ["google_client.json"]:
        if (d / name).exists():
            return d / name
    found = sorted(d.glob("client_secret_*.json"))
    if len(found) == 1:
        return found[0]
    raise AuthError(f"no OAuth client found: save your Desktop-app client JSON as {d / 'google_client.json'}"
                    + (f" or {d / f'google_client_{mailbox}.json'}" if mailbox else ""))


def expired_msg(mailbox):
    return (f"token for {mailbox} expired (Testing-mode tokens last 7 days): "
            f"run `coldstart auth {mailbox}`")


def is_authorized(mailbox):
    return token_path(mailbox).exists()


def _save(creds, mailbox):
    p = token_path(mailbox)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    os.chmod(p, 0o600)


def load_credentials(mailbox):
    """Valid credentials for `mailbox`, refreshing if needed; AuthError otherwise."""
    if mailbox not in MAILBOXES:
        raise AuthError(f"unknown mailbox {mailbox!r}; use one of {', '.join(MAILBOXES)}")
    p = token_path(mailbox)
    if not p.exists():
        raise AuthError(f"{mailbox} is not authorized: run `coldstart auth {mailbox}`")
    try:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
    except ImportError:
        raise AuthError('Gmail support is not installed: pip install -e ".[gmail]"')
    try:
        # use the scopes the token was granted with: asking for more on refresh would fail
        creds = Credentials.from_authorized_user_file(str(p))
    except (ValueError, OSError) as e:
        raise AuthError(f"token for {mailbox} is unreadable ({e}): run `coldstart auth {mailbox}`")
    if not creds.valid:
        if not creds.refresh_token:
            raise AuthError(expired_msg(mailbox))
        try:
            creds.refresh(Request())
        except RefreshError:
            raise AuthError(expired_msg(mailbox)) from None
        _save(creds, mailbox)
    return creds


def token_scopes(mailbox):
    """Scopes the saved token was granted (empty if there's no readable token)."""
    import json
    try:
        data = json.loads(token_path(mailbox).read_text())
    except (OSError, ValueError):
        return []
    sc = data.get("scopes") or []
    return sc.split() if isinstance(sc, str) else list(sc)


def scopes_for(mailbox, extra=()):
    """The Gmail scopes, plus each requested extra set, plus any extra scopes the existing token
    already has (re-running `auth` without --scopes never drops the resume permission)."""
    want = list(SCOPES)
    for name in extra:
        if name not in SCOPE_SETS:
            raise AuthError(f"unknown scope set {name!r}; use one of {', '.join(SCOPE_SETS)}")
        want += SCOPE_SETS[name]
    for sc in token_scopes(mailbox):
        if any(sc in v for v in SCOPE_SETS.values()):
            want.append(sc)
    return list(dict.fromkeys(want))


def authorize(conn, mailbox, out=print, extra_scopes=()):
    """Interactive browser sign-in; saves the token and records the address in `mailboxes`."""
    if mailbox not in MAILBOXES:
        raise AuthError(f"unknown mailbox {mailbox!r}; use one of {', '.join(MAILBOXES)}")
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise AuthError('Gmail support is not installed: pip install -e ".[gmail]"')
    scopes = scopes_for(mailbox, extra_scopes)
    flow = InstalledAppFlow.from_client_secrets_file(str(client_path(mailbox)), scopes)
    out(f"Opening a browser to sign in to your {mailbox} account...")
    try:
        creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=300,
                                      authorization_prompt_message="If no browser opened, visit: {url}",
                                      success_message="Coldstart is authorized. You can close this tab.")
    except Exception as e:  # access_denied, admin_policy_enforced, timeout, closed tab...
        hint = (" USC's Google Workspace admin may block third-party apps; everything else works "
                "with only `personal` authorized." if mailbox == "usc" else "")
        raise AuthError(f"sign-in for {mailbox} did not complete ({type(e).__name__}: {e}).{hint}")
    if creds is None:
        raise AuthError(f"sign-in for {mailbox} timed out or was blocked; nothing was saved")
    _save(creds, mailbox)

    from .client import GmailClient
    profile = GmailClient(creds).profile()
    with conn:
        conn.execute(
            "INSERT INTO mailboxes(name, address, history_id) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET address=excluded.address, history_id=excluded.history_id",
            (mailbox, profile["emailAddress"], str(profile.get("historyId", ""))))
    missing = [sc for sc in scopes if not creds.has_scopes([sc])]
    out(f"{mailbox}: authorized as {profile['emailAddress']} at "
        f"{datetime.now().isoformat(timespec='seconds')}; token in {token_path(mailbox)}")
    if missing:
        out("warning: these permissions were not granted (tick every box on the consent screen): "
            + ", ".join(sc.rsplit("/", 1)[-1] for sc in missing))
    return profile["emailAddress"]


def require_scope(creds, scope, mailbox, why):
    if not creds.has_scopes([scope]):
        extra = "".join(f" --scopes {name}" for name, v in SCOPE_SETS.items() if scope in v)
        raise AuthError(f"{why} needs the {scope.rsplit('/', 1)[-1]} permission, which the {mailbox} "
                        f"token doesn't have: run `coldstart auth {mailbox}{extra}` to re-consent")
