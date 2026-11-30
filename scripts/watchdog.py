"""Hourly health check for the panel process. Run from cron, not from the panel.

It lives outside the service on purpose: a panel stuck in a loop cannot report its
own health. Each run measures the process (resident memory, threads, open file
descriptors) and asks it for a response, appends one line to a log, and restarts
the service only when a limit is breached on two runs in a row and the last
restart was long enough ago. Restarting is safe for downloads: the queue is kept
in panel.db and whatever was running resumes on boot.

Standard library only, so it works whatever state the panel is in.

Configuration, all optional, from the environment:
  SCPANEL_SERVICE      systemd unit name            (default scpanel.service)
  SCPANEL_URL          URL the panel answers on     (default http://127.0.0.1:8100/)
  WATCHDOG_STATE_DIR   where state and log live     (default ~/scpanel-config)
  WATCHDOG_RSS_MB      resident memory limit, MB    (default 600)
  WATCHDOG_THREADS     thread limit                 (default 200)
  WATCHDOG_FDS         open descriptor limit        (default 400)
  WATCHDOG_COOLDOWN_H  hours between two restarts   (default 6)
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SERVICE = os.environ.get("SCPANEL_SERVICE", "scpanel.service")
URL = os.environ.get("SCPANEL_URL", "http://127.0.0.1:8100/")
STATE_DIR = Path(os.environ.get("WATCHDOG_STATE_DIR", Path.home() / "scpanel-config"))
RSS_LIMIT_MB = float(os.environ.get("WATCHDOG_RSS_MB", 600))
THREAD_LIMIT = int(os.environ.get("WATCHDOG_THREADS", 200))
FD_LIMIT = int(os.environ.get("WATCHDOG_FDS", 400))
COOLDOWN_S = float(os.environ.get("WATCHDOG_COOLDOWN_H", 6)) * 3600

STATE_FILE = STATE_DIR / "watchdog-state.json"
LOG_FILE = STATE_DIR / "watchdog.log"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def main_pid() -> int:
    out = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", SERVICE],
                         capture_output=True, text=True, timeout=30).stdout.strip()
    return int(out or 0)


def measure(pid: int) -> dict:
    """Memory, threads and descriptors of the process. Empty when it is not running."""
    if pid <= 0 or not os.path.exists(f"/proc/{pid}"):
        return {}
    status = {}
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            key, _, value = line.partition(":")
            status[key] = value.strip()
    return {
        "rss_mb": round(int(status.get("VmRSS", "0 kB").split()[0]) / 1024, 1),
        "threads": int(status.get("Threads", "0")),
        "fds": len(os.listdir(f"/proc/{pid}/fd")),
    }


def answers() -> bool:
    """The panel responds. 401 counts: the sign-in page is the expected answer."""
    try:
        urllib.request.urlopen(URL, timeout=15)
        return True
    except urllib.error.HTTPError as e:
        return e.code == 401
    except (urllib.error.URLError, OSError):
        return False


def breaches(metrics: dict, up: bool) -> list[str]:
    problems = []
    if not up:
        problems.append("no response")
    if not metrics:
        problems.append("not running")
        return problems
    if metrics["rss_mb"] > RSS_LIMIT_MB:
        problems.append(f"memory {metrics['rss_mb']} MB > {RSS_LIMIT_MB:g}")
    if metrics["threads"] > THREAD_LIMIT:
        problems.append(f"threads {metrics['threads']} > {THREAD_LIMIT}")
    if metrics["fds"] > FD_LIMIT:
        problems.append(f"descriptors {metrics['fds']} > {FD_LIMIT}")
    return problems


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {"breached_last_run": False, "last_restart": 0.0}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE_FILE)


def log(entry: dict) -> None:
    with open(LOG_FILE, "a") as f:
        f.write(json.dumps(entry) + "\n")


def run() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    metrics = measure(main_pid())
    up = answers()
    problems = breaches(metrics, up)
    breached = bool(problems)
    since_restart = time.time() - state.get("last_restart", 0.0)

    action = "none"
    if breached and state.get("breached_last_run") and since_restart >= COOLDOWN_S:
        result = subprocess.run(["sudo", "-n", "systemctl", "restart", SERVICE],
                                capture_output=True, text=True, timeout=120)
        action = "restarted" if result.returncode == 0 else f"restart failed: {result.stderr.strip()}"
        if result.returncode == 0:
            state["last_restart"] = time.time()
    elif breached and state.get("breached_last_run"):
        action = f"restart held back: last one {since_restart / 3600:.1f} h ago"

    state["breached_last_run"] = breached
    save_state(state)
    log({"at": _now(), "metrics": metrics, "responds": up, "problems": problems, "action": action})
    return 0 if not breached else 1


if __name__ == "__main__":
    sys.exit(run())
