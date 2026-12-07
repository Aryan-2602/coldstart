"""Assemble the StateGraph, checkpoint it in data/graph.db, and start / resume a RUN.

  sync -> safeguards -> followups -> source -> intake -?-> compose -> tailor -> approve -> send -> report
                                                       \\-> report   (cap is 0, sending is blocked, or no
                                                                     verified leads: compose..send skipped)
Thread id = "<date>-run<N>": re-running the same RUN the same day doesn't redo finished nodes (a finished
run is reported as such; a crashed one resumes from its last checkpoint; a paused one waits for
`coldstart approve` / `coldstart reject`).
"""
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .nodes import NODES, ORDER
from .state import RunState


def route_after_intake(state):
    caps = state.get("caps") or {}
    if state.get("blocked"):
        return "report"
    if caps.get("allowed", 0) <= 0:
        return "report"
    if (state.get("intake") or {}).get("verified_leads", 0) == 0:
        return "report"
    return "compose"


def build(deps, checkpointer=None):
    from langgraph.graph import END, START, StateGraph
    g = StateGraph(RunState)
    for name in ORDER:
        g.add_node(name, (lambda n: lambda state: NODES[n](state, deps))(name))
    g.add_edge(START, "sync")
    for a, b in zip(ORDER[:4], ORDER[1:5]):                # sync -> safeguards -> followups -> source -> intake
        g.add_edge(a, b)
    g.add_conditional_edges("intake", route_after_intake, {"compose": "compose", "report": "report"})
    for a, b in zip(ORDER[5:9], ORDER[6:10]):              # compose -> tailor -> approve -> send -> report
        g.add_edge(a, b)
    g.add_edge("report", END)
    return g.compile(checkpointer=checkpointer)


def saver(path):
    from langgraph.checkpoint.sqlite import SqliteSaver
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(str(path), check_same_thread=False))


def run_number_for(now):
    """RUN 1 / 2 / 3 from the Pacific hour (6 / 7 / 8), like the schedule; earlier -> 1, later -> 3."""
    return 1 if now.hour <= 6 else 2 if now.hour == 7 else 3


def local_now(cfg, now=None):
    tz = ZoneInfo(cfg["schedule"]["tz"])
    now = now or datetime.now(tz)
    return now.replace(tzinfo=tz) if now.tzinfo is None else now.astimezone(tz)


def thread_id(day, n):
    return f"{day}-run{n}"


def _waiting(snap):
    return bool(snap.next) and any(getattr(t, "interrupts", None) for t in snap.tasks)


def start(deps, *, run_number=None, shadow=None, graph_db=None):
    """(status, state, thread): status 'done' | 'already_done' | 'waiting_approval' | 'resumed'."""
    cfg = deps.cfg
    now = local_now(cfg, deps.now)
    n = run_number or run_number_for(now)
    tid = thread_id(now.date().isoformat(), n)
    graph = build(deps, saver(graph_db or cfg["run"]["graph_db"]))
    conf = {"configurable": {"thread_id": tid}}
    snap = graph.get_state(conf)
    if snap.values and not snap.next:
        return "already_done", snap.values, tid
    if _waiting(snap):
        return "waiting_approval", snap.values, tid
    if snap.next:                                          # crashed mid-run: continue from the checkpoint
        graph.invoke(None, conf)
        status = "resumed"
    else:
        graph.invoke({"run_number": n, "day": now.date().isoformat(),
                      "shadow": cfg["run"]["shadow"] if shadow is None else shadow}, conf)
        status = "done"
    snap = graph.get_state(conf)
    return ("waiting_approval" if _waiting(snap) else status), snap.values, tid


def waiting_threads(deps, graph_db=None, day=None):
    cfg = deps.cfg
    day = day or local_now(cfg, deps.now).date().isoformat()
    graph = build(deps, saver(graph_db or cfg["run"]["graph_db"]))
    out = []
    for n in (1, 2, 3):
        conf = {"configurable": {"thread_id": thread_id(day, n)}}
        snap = graph.get_state(conf)
        if _waiting(snap):
            drafts = [d for t in snap.tasks for i in (t.interrupts or []) for d in (i.value or {}).get("drafts", [])]
            out.append((thread_id(day, n), drafts))
    return out


def resume(deps, decision, *, thread=None, graph_db=None):
    """Resume a paused RUN with {"approve": "all" | [draft ids], "reject": [draft ids]}."""
    from langgraph.types import Command
    cfg = deps.cfg
    waiting = waiting_threads(deps, graph_db)
    if thread is None:
        if not waiting:
            return "nothing_waiting", None, None
        thread = waiting[-1][0]
    graph = build(deps, saver(graph_db or cfg["run"]["graph_db"]))
    conf = {"configurable": {"thread_id": thread}}
    graph.invoke(Command(resume=decision), conf)
    snap = graph.get_state(conf)
    return ("waiting_approval" if _waiting(snap) else "done"), snap.values, thread
