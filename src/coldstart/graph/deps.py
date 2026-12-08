"""What the nodes need from the outside world, injected so the graph runs on fakes in tests."""
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from ..store import db


@dataclass
class Deps:
    cfg: dict
    db_path: str
    gmail_factory: Callable                       # mailbox -> Gmail client
    mailboxes: list                               # authorized mailboxes
    now: Optional[datetime] = None
    llm_factory: Optional[Callable] = None        # () -> LLM (the writer)
    sourcing_llm_factory: Optional[Callable] = None   # () -> LLM for sourcing (temperature 0, retries)
    fetch_factory: Optional[Callable] = None      # () -> HTTP fetcher (sourcing)
    tailor: Optional[Callable] = None             # (conn, cfg, lead_id) -> "passed" | "rejected" | "error: ..."
    source: Optional[Callable] = None             # sourcing.run.run, replaceable in tests
    check: Optional[Callable] = None              # component 1 checker (email -> verdict dict)
    classify: Optional[Callable] = None           # reply classifier (None: keyword rules only)
    logs_dir: str = "data/logs"
    bounced_path: str = "data/bounced.txt"
    sleep: Callable = time.sleep
    rand: Callable = random.uniform
    out: Callable = print
    _gmail: dict = field(default_factory=dict)

    def connect(self):
        """A fresh connection per node (LangGraph may run nodes on worker threads)."""
        return db.init_db(db.connect(self.db_path))

    def gmail(self, mailbox):
        if mailbox not in self._gmail:
            self._gmail[mailbox] = self.gmail_factory(mailbox)
        return self._gmail[mailbox]

    def sender_address(self, conn):
        mb = self.cfg["sender"]["mailbox"]
        row = conn.execute("SELECT address FROM mailboxes WHERE name = ?", (mb,)).fetchone()
        return (row["address"] if row and row["address"] else self.gmail(mb).profile()["emailAddress"]).lower()
