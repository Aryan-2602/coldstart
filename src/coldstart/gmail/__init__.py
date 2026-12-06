"""coldstart.gmail: read-only Gmail access and the inbox watcher."""
from .auth import AuthError, MAILBOXES, load_credentials, authorize, is_authorized
from .watcher import sync_mailbox, thread_hex, failed_recipients, is_auto_reply

__all__ = ["AuthError", "MAILBOXES", "load_credentials", "authorize", "is_authorized",
           "sync_mailbox", "thread_hex", "failed_recipients", "is_auto_reply"]
