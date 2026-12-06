"""Thin read-only wrapper around the Gmail API, plus the Protocol tests fake."""
from typing import Optional, Protocol

from .auth import AuthError, expired_msg


class Gmail(Protocol):
    def profile(self) -> dict: ...
    def list_messages(self, query: str) -> list: ...                 # [{'id', 'threadId'}, ...]
    def get_message(self, id: str, format: str = "metadata") -> dict: ...
    def get_thread(self, id: str, format: str = "metadata") -> Optional[dict]: ...  # None if missing


class GmailSender(Gmail, Protocol):
    def send_message(self, raw: str, thread_id: Optional[str] = None) -> dict: ...
    def create_draft(self, raw: str, thread_id: Optional[str] = None) -> dict: ...


class GmailClient:
    """Read calls, plus send/draft for the follow-up sender. Nothing labels, trashes or
    modifies existing mail; the inbox watcher only uses the read calls."""

    def __init__(self, creds, mailbox="personal"):
        from googleapiclient.discovery import build
        self.mailbox = mailbox
        self._svc = build("gmail", "v1", credentials=creds, cache_discovery=False)

    def _run(self, req):
        from google.auth.exceptions import RefreshError
        try:
            return req.execute(num_retries=2)
        except RefreshError:
            raise AuthError(expired_msg(self.mailbox)) from None

    def profile(self):
        return self._run(self._svc.users().getProfile(userId="me"))

    def list_messages(self, query, limit=500):
        out, token = [], None
        while len(out) < limit:
            r = self._run(self._svc.users().messages().list(
                userId="me", q=query, pageToken=token, maxResults=min(100, limit - len(out))))
            out += r.get("messages", [])
            token = r.get("nextPageToken")
            if not token:
                break
        return out

    def get_message(self, id, format="metadata"):
        return self._run(self._svc.users().messages().get(userId="me", id=id, format=format))

    def get_thread(self, id, format="metadata"):
        from googleapiclient.errors import HttpError
        try:
            return self._run(self._svc.users().threads().get(userId="me", id=id, format=format))
        except HttpError as e:
            if e.resp.status in (400, 404):   # unknown or malformed id
                return None
            raise

    def send_message(self, raw, thread_id=None):
        body = {"raw": raw, **({"threadId": thread_id} if thread_id else {})}
        return self._run(self._svc.users().messages().send(userId="me", body=body))

    def create_draft(self, raw, thread_id=None):
        msg = {"raw": raw, **({"threadId": thread_id} if thread_id else {})}
        return self._run(self._svc.users().drafts().create(userId="me", body={"message": msg}))
