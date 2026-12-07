"""Saving and emailing run reports (follow-ups, new emails, or both from `coldstart run`)."""
from pathlib import Path

from .followup.send import build_mime, deliver


def publish(md, *, title, today, logs_dir, gmail=None, address=None, email=False, active=True, out=print):
    """Append to data/logs/<date>.md, overwrite last_run.md, and optionally email it to `address`.
    Scheduled runs happen three times a day: a quiet run only emails if nothing went out today."""
    logs_dir = Path(logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)
    day_log = logs_dir / f"{today.isoformat()}.md"
    with day_log.open("a") as f:
        f.write(md + "\n")
    (logs_dir / "last_run.md").write_text(md)
    marker = logs_dir / f"{today.isoformat()}.emailed"
    if email and gmail is not None and address and (active or not marker.exists()):
        try:
            msg = build_mime(from_addr=address, to=address, subject=f"{title} \u2013 {today.isoformat()}", body=md, kind="report")
            deliver(gmail, msg, None, "send")
            marker.touch()
        except Exception as e:
            out(f"error: could not email the report ({type(e).__name__}: {e})")
            with day_log.open("a") as f:
                f.write(f"_report email failed: {type(e).__name__}_\n\n")
