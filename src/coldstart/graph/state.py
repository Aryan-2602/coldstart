"""The graph's state. Everything in it is plain JSON (the checkpointer stores it)."""
import operator
from typing import Annotated, TypedDict


class RunState(TypedDict, total=False):
    run_number: int
    day: str                                       # ISO date (Pacific)
    shadow: bool                                   # no Gmail writes
    done: Annotated[list, operator.add]            # nodes finished, in order
    skipped: Annotated[list, operator.add]         # [node, reason]
    errors: Annotated[list, operator.add]          # "node: error"
    blocked: Annotated[list, operator.add]         # why sending is unsafe this run (e.g. sync failed)
    sync: dict
    caps: dict                                     # {cap, sent_today, allowed, notes}
    followups: dict
    source: dict
    intake: dict
    compose: dict
    tailor: dict
    approval: dict                                 # {mode, approved: [draft ids], rejected: [draft ids]}
    send: dict
    shadow_cmp: dict
    report: dict
