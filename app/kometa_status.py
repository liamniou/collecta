"""Kometa status for the Kometa page: run history parsed from Kometa's own logs, Plex collections,
and starting runs inside the Kometa container.

Kometa writes one log per run (`logs/meta.log`) and rotates older runs to `meta-1.log`, `meta-2.log`…
"""
import glob
import os
import re
import time
from datetime import datetime

import requests

from . import config
from .publishers import kometa

_LINE = re.compile(r"^\[(?P<ts>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+\]\s+\[[^\]]*\]\s+\[(?P<level>[A-Z]+)\]\s*\|?(?P<msg>.*?)\|?\s*$")
_FINISH = re.compile(r"Start Time: (?P<s>[\d:]+ [\d-]+)\s+Finished: (?P<f>[\d:]+ [\d-]+)\s+Run Time: (?P<rt>[\d:]+)")
_SUMMARY_ROW = re.compile(r"^\s*(?P<title>.+?)\s*\|\s*(?P<add>\d+)\s*\|\s*(?P<keep>\d+)\s*\|\s*(?P<rem>\d+)\s*\|\s*(?P<rt>[\d:]+)\s*\|\s*(?P<status>.*?)\s*$")
_SECTION = re.compile(r"^=+ (?P<name>[^=|]+?) =+$")
_COUNT_ROW = re.compile(r"^\s*(?P<n>\d+)\s*\|\s*(?P<msg>.+?)\s*$")
# A run whose log hasn't been written to for this long without "Finished Run" was interrupted.
_STALE_SECONDS = 30 * 60


def _logs_dir() -> str:
    return os.path.join(config.KOMETA_CONFIG_DIR, "logs")


def log_files() -> list[str]:
    """meta.log first, then rotated runs newest → oldest."""
    files = glob.glob(os.path.join(_logs_dir(), "meta*.log"))

    def order(path):
        name = os.path.basename(path)
        m = re.match(r"meta-(\d+)\.log$", name)
        return 0 if name == "meta.log" else (int(m.group(1)) if m else 10_000)
    return sorted(files, key=order)


def _run_id(path: str) -> str:
    return os.path.basename(path)[:-4]  # "meta", "meta-1", …


def _path_for(run_id: str) -> str:
    if not re.fullmatch(r"meta(-\d{1,3})?", run_id or ""):
        raise ValueError("bad run id")
    path = os.path.join(_logs_dir(), run_id + ".log")
    if not os.path.isfile(path):
        raise FileNotFoundError(run_id)
    return path


def describe_command(cmd: str) -> tuple[str, str]:
    """(kind, human label) for a Kometa run command."""
    cmd = (cmd or "").strip()
    if not cmd or "tail -f" in cmd:
        return "scheduled", "Scheduled run"
    for flag, kind, label in (("--run-files", "files", "Files"), ("--run-collections", "collections", "Collections"),
                              ("--run-libraries", "libraries", "Library")):
        if flag in cmd:
            value = cmd.split(flag, 1)[1].strip().split(" --")[0].strip().strip('"')
            return kind, f"{label}: {value.replace('|', ', ')}"
    if "--playlists-only" in cmd:
        return "playlists", "Playlists only"
    if "--run" in cmd:
        return "full", "Full run"
    return "other", cmd


def parse_run(path: str, with_details: bool = False) -> dict:
    with open(path, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    run = {"id": _run_id(path), "command": "", "started": "", "finished": "", "run_time": "",
           "errors": 0, "warnings": 0, "collections": 0}
    errors, warnings, collections = [], [], []
    section = ""
    finished = False
    for raw in lines:
        m = _LINE.match(raw)
        if not m:
            continue
        msg = m.group("msg").strip()
        if not run["started"]:
            run["started"] = m.group("ts")
        if msg.startswith("Run Command:"):
            run["command"] = msg.split(":", 1)[1].strip()
        elif msg == "Finished Run":
            finished = True
        elif (f := _FINISH.search(msg)):
            finished = True
            run["run_time"] = f.group("rt")
            run["finished"] = datetime.strptime(f.group("f"), "%H:%M:%S %Y-%m-%d").strftime("%Y-%m-%d %H:%M:%S")
        if m.group("level") in ("ERROR", "CRITICAL"):
            errors.append(msg)
        elif (sec := _SECTION.match(msg)):
            section = sec.group("name")
        elif section.endswith(" Summary") and section not in ("Warning Summary", "Error Summary") and (r := _SUMMARY_ROW.match(msg)):
            if r.group("title") != "Title":
                collections.append({"library": section[: -len(" Summary")], "title": r.group("title"),
                                    "added": int(r.group("add")), "unchanged": int(r.group("keep")),
                                    "removed": int(r.group("rem")), "run_time": r.group("rt"),
                                    "status": r.group("status")})
        elif section == "Warning Summary" and (r := _COUNT_ROW.match(msg)):
            warnings.append({"count": int(r.group("n")), "message": r.group("msg")})

    unique_errors = list(dict.fromkeys(errors))
    kind, label = describe_command(run["command"])
    age = time.time() - os.path.getmtime(path)
    run.update({
        "kind": kind, "label": label,
        "state": "finished" if finished else ("running" if age < _STALE_SECONDS else "interrupted"),
        "errors": len(unique_errors), "warnings": sum(w["count"] for w in warnings),
        "collections": len(collections),
        "changes": sum(c["added"] + c["removed"] for c in collections),
    })
    if with_details:
        run.update({"error_messages": unique_errors[:50], "warning_summary": warnings[:100],
                    "collection_summary": collections})
    return run


def runs(limit: int = 25) -> list[dict]:
    out = []
    for path in log_files()[:limit]:
        try:
            out.append(parse_run(path))
        except OSError:
            continue
    return out


def run_details(run_id: str) -> dict:
    return parse_run(_path_for(run_id), with_details=True)


def log_tail(run_id: str, lines: int = 400, level: str = "") -> dict:
    """Last `lines` log lines without Kometa's box-drawing; level=problems keeps WARNING/ERROR only."""
    path = _path_for(run_id)
    with open(path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read().splitlines()
    out = []
    for ln in raw:
        m = _LINE.match(ln)
        if not m:
            continue
        msg = m.group("msg").rstrip()
        if not msg.strip() or set(msg.strip()) <= set("=|- "):
            continue
        if level == "problems" and m.group("level") not in ("WARNING", "ERROR", "CRITICAL"):
            continue
        out.append({"ts": m.group("ts")[11:], "level": m.group("level"), "msg": msg.strip()})
    return {"id": run_id, "total": len(out), "lines": out[-lines:]}


def active_processes() -> list[dict]:
    """Runs exec'd into the Kometa container (excludes its idle scheduler process)."""
    import docker

    top = docker.from_env().containers.get(config.KOMETA_CONTAINER).top(ps_args="-eo pid,etimes,args")
    out = []
    for pid, elapsed, args in (p[:3] for p in top.get("Processes", [])):
        if "kometa.py" in args and "--run" in args and not args.startswith("/tini"):
            out.append({"pid": pid, "elapsed": int(elapsed or 0), "command": args.split("kometa.py", 1)[1].strip()})
    return out


def status() -> dict:
    latest = parse_run(log_files()[0]) if log_files() else None
    try:
        procs, container_error = active_processes(), ""
    except Exception as exc:  # noqa: BLE001
        procs, container_error = [], str(exc)
    running = bool(procs) or bool(latest and latest["state"] == "running")
    return {"running": running, "processes": procs, "latest": latest, "container": config.KOMETA_CONTAINER,
            "container_error": container_error, "library": config.KOMETA_LIBRARY}


def plex_collections() -> list[dict]:
    url, headers, key = kometa._plex()
    resp = requests.get(f"{url}/library/sections/{key}/collections", headers=headers, timeout=20)
    resp.raise_for_status()
    items = resp.json().get("MediaContainer", {}).get("Metadata", [])
    return [{"title": c.get("title", ""), "count": int(c.get("childCount") or 0),
             "updated": datetime.fromtimestamp(int(c["updatedAt"])).isoformat() if c.get("updatedAt") else "",
             "smart": bool(c.get("smart"))} for c in items]


def start_run(mode: str, value: str = "") -> str:
    """Start a detached run. mode: library | collection | files."""
    if mode == "library":
        args = ["--run", "--run-libraries", config.KOMETA_LIBRARY]
    elif mode == "collection" and value:
        args = ["--run", "--run-collections", value]
    elif mode == "files" and value:
        args = ["--run", "--run-files", value]
    else:
        raise ValueError("Unknown run type.")
    if active_processes():
        raise RuntimeError("Kometa is already running; wait for it to finish.")
    import docker

    container = docker.from_env().containers.get(config.KOMETA_CONTAINER)
    # Argument list, no shell: names can't inject anything.
    container.exec_run(["python3", "kometa.py", *args], detach=True)
    return " ".join(args)
