"""Read-only sources for container and Traefik views."""

import json
import os
import re
import stat
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Optional


TRAEFIK_LOG = Path("/etc/dokploy/traefik/dynamic/access.log")
TRAEFIK_TAIL_BYTES = 2 * 1024 * 1024
RECENT_REQUESTS = 200


def visible_text(value, limit=256):
    return "".join(char if char.isprintable() else "?" for char in str(value)[:limit])


class Request(NamedTuple):
    started: float
    elapsed_ms: Optional[float]
    host: str
    method: str
    path: str
    status: int


class Traffic(NamedTuple):
    recent: tuple = ()
    requests: int = 0
    errors: int = 0
    partial: bool = False
    issue: str = ""


def read_request(line):
    try:
        entry = json.loads(line)
        if not isinstance(entry, dict) or not entry.get("RequestMethod"):
            return None
        started = datetime.fromisoformat((entry.get("StartUTC") or entry["StartLocal"]).replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        status = int(entry["DownstreamStatus"])
        duration = entry.get("Duration")
        elapsed = int(duration) / 1_000_000 if duration is not None else None
        if status != 0 and not 100 <= status <= 599:
            return None
        if elapsed is not None and elapsed < 0:
            return None
        path = str(entry.get("RequestPath") or "/").partition("?")[0].partition("#")[0]
        return Request(started.timestamp(), elapsed, visible_text(entry.get("RequestHost") or "-"),
                       visible_text(entry["RequestMethod"], 16), visible_text(path), status)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError, RecursionError):
        return None


def traefik_info(path, now=None):
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode):
                return Traffic(issue="Access log must be a regular file")
            start = max(0, info.st_size - TRAEFIK_TAIL_BYTES)
            source.seek(max(0, start - 1))
            data = source.read(min(info.st_size, TRAEFIK_TAIL_BYTES + 1))
            if start:
                data = data.partition(b"\n")[2]
    except FileNotFoundError:
        return Traffic(issue="Access log not found")
    except PermissionError:
        return Traffic(issue="Access log is not readable")
    except OSError:
        return Traffic(issue="Could not read the access log")

    # Reopen the file on each poll so truncated or replaced Dokploy logs are picked up.
    now = time.time() if now is None else now
    recent = deque(maxlen=RECENT_REQUESTS)
    count = errors = 0
    covers_window = False
    for line in data.splitlines():
        request = read_request(line)
        if request is None:
            continue
        recent.append(request)
        completed = request.started + (request.elapsed_ms or 0) / 1000
        covers_window |= completed <= now - 60
        if now - 60 < completed <= now:
            count += 1
            errors += 500 <= request.status < 600

    if not recent and data.strip():
        return Traffic(issue="No Traefik JSON requests found")
    return Traffic(tuple(reversed(recent)), count, errors, start > 0 and not covers_window)


class Container(NamedTuple):
    project: str
    name: str
    status: str
    priority: int
    cpu: str
    memory: str
    rx: str
    tx: str


def container_status(row):
    state = row.get("State", "").lower()
    status = row.get("Status", "").lower()
    health = row.get("HealthStatus", "").lower()
    if state == "running":
        if health == "unhealthy" or "unhealthy" in status:
            return "UNHEALTHY", 0
        if health == "starting" or "health: starting" in status:
            return "STARTING", 1
        if health == "healthy" or "(healthy)" in status:
            return "HEALTHY", 2
        return "RUNNING", 2
    if state in ("dead", "restarting"):
        return state.upper(), 0
    if state == "exited":
        code = re.match(r"exited \((\d+)\)", status)
        if code and code[1] != "0":
            return f"EXIT {code[1]}", 0
        return "STOPPED", 3
    return (state.upper(), 1) if state else ("UNKNOWN", 3)


def container_list(rows, stats):
    samples = {}
    for sample in stats or ():
        identifier = sample.get("ID") or sample.get("Container")
        if identifier:
            samples[identifier[:12]] = sample
    result = []
    for row in rows or ():
        labels = dict(part.split("=", 1) for part in row.get("Labels", "").split(",") if "=" in part)
        compose = labels.get("com.docker.compose.project", "")
        project = compose or labels.get("com.docker.stack.namespace") or labels.get("com.docker.swarm.service.name") or "Standalone"
        name = row.get("Names") or row.get("ID") or "-"
        if compose and name.startswith(compose + "-"):
            name = name[len(compose) + 1:]
        status, priority = container_status(row)
        metrics = samples.get(row.get("ID", "")[:12], {}) if row.get("State") == "running" else {}
        rx, _, tx = metrics.get("NetIO", "").partition(" / ")
        result.append(Container(visible_text(project), visible_text(name), status, priority,
                                metrics.get("CPUPerc") or "-", metrics.get("MemUsage", "").partition(" / ")[0] or "-",
                                rx or "-", tx or "-"))
    return sorted(result, key=lambda item: (item.priority, item.status != "UNHEALTHY",
                                            item.project.casefold(), item.name.casefold()))
