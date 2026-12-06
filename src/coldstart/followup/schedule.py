"""launchd agent that runs `coldstart run` (sync, follow-ups, new emails) on the configured weekday hours (macOS)."""
import os
import plistlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

LABEL = "dev.coldstart.followups"


def plist_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def build_plist(cfg, workdir, python=sys.executable):
    sch = cfg["schedule"]
    days = range(1, 6) if sch["weekdays_only"] else [None]   # launchd: 1 = Monday ... 5 = Friday
    intervals = [{**({"Weekday": d} if d else {}), "Hour": h, "Minute": sch["run_minute"]}
                 for d in days for h in sch["run_hours"]]
    logs = Path(workdir) / "data" / "logs"
    return {
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "coldstart.cli", "run"],
        "WorkingDirectory": str(workdir),
        "StartCalendarInterval": intervals,
        "StandardOutPath": str(logs / "launchd.out.log"),
        "StandardErrorPath": str(logs / "launchd.err.log"),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"},
        "RunAtLoad": False,
    }


def tz_warning(cfg):
    """launchd fires in the Mac's local time; warn if that isn't the configured zone."""
    now = datetime.now().astimezone()
    cfg_off = datetime.now(ZoneInfo(cfg["schedule"]["tz"])).utcoffset()
    if now.utcoffset() != cfg_off:
        return (f"warning: this Mac's time zone (UTC{now:%z}) differs from schedule.tz "
                f"({cfg['schedule']['tz']}); launchd will fire at local {cfg['schedule']['run_hours']}")
    return None


def install(cfg, workdir, out=print):
    p = plist_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    (Path(workdir) / "data" / "logs").mkdir(parents=True, exist_ok=True)
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(p)], capture_output=True)  # replace if loaded
    p.write_bytes(plistlib.dumps(build_plist(cfg, workdir)))
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(p)], capture_output=True, text=True)
    if r.returncode != 0:
        out(f"error: launchctl bootstrap failed: {r.stderr.strip()}")
        return 1
    out(f"installed {p}")
    if w := tz_warning(cfg):
        out(w)
    return 0


def uninstall(out=print):
    p = plist_path()
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(p)], capture_output=True)
    if p.exists():
        p.unlink()
        out(f"removed {p}")
    else:
        out("not installed")
    return 0
