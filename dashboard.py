#!/usr/bin/env python3
"""Read-only, full-screen Linux DevOps dashboard."""
import argparse
import csv
import json
import os
import platform
import re
import socket
import ssl
import subprocess
import sys
import termios
import time
import tty
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from math import isfinite
from pathlib import Path
from select import select
from typing import NamedTuple, Optional
from urllib.parse import quote, urlsplit

import psutil
from rich import box
from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from monitoring import TRAEFIK_LOG, container_list, container_status, traefik_info, visible_text

BG = "#0c1922"
BORDER = "#315660"
CYAN = "#50ddd5"
MUTED = "#91a9b8"
GREEN = "#76dfa5"
BLUE = "#71b4fb"
GOLD = "#e9c272"
PURPLE = "#b59af5"
RED = "#ff7878"
HISTORY_SIZE = 120
DEFAULT_WARN = 85
LOCAL_GPU_DRIVERS = {"AMD": ("amdgpu", "radeon"), "Intel": ("i915", "xe")}
DEFAULT_SERVICES = ["Dokploy=dokploy", "PostgreSQL=postgres,postgresql", "Redis=redis", "Gitea=gitea", "MinIO=minio", "Qdrant=qdrant"]


def cmd(*args, timeout=3):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        return (p.stdout, None) if p.returncode == 0 else ("", p.stderr.strip() or f"exit {p.returncode}")
    except (OSError, subprocess.TimeoutExpired) as e:
        return "", str(e)


def number(value):
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        return None
    return parsed if isfinite(parsed) else None


def nvidia_present(pci_devices=Path("/sys/bus/pci/devices")):
    for vendor in pci_devices.glob("*/vendor"):
        try:
            if vendor.read_text().strip() == "0x10de" and vendor.with_name("class").read_text().startswith("0x03"):
                return True
        except OSError:
            continue
    return False


def gpu_info(index):
    out, err = cmd("nvidia-smi", "-i", str(index),
                   "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                   "--format=csv,noheader,nounits")
    if err:
        return None, err
    rows = list(csv.reader(out.splitlines(), skipinitialspace=True))
    if not rows or len(rows[0]) != 6:
        return None, "Unexpected NVIDIA response"
    name, *values = rows[0]
    return dict(zip(("name", "usage", "used", "total", "temp", "power"), [name, *map(number, values)])), None


def hardware_temperatures():
    read_sensors = getattr(psutil, "sensors_temperatures", None)
    try:
        sensors = read_sensors() if read_sensors else {}
    except OSError:
        sensors = {}

    def hottest(entries):
        return max((sensor.current for sensor in entries if isfinite(sensor.current)), default=None)

    intel = sensors.get("coretemp", ())
    amd = sensors.get("k10temp", ())
    cpu = hottest(sensor for sensor in intel if sensor.label.startswith(("Package id ", "Physical id ")))
    if cpu is None:
        cpu = hottest(sensor for sensor in amd if sensor.label == "Tdie")
    if cpu is None:
        cpu = hottest(sensor for sensor in amd if sensor.label == "Tctl")
    if cpu is None:
        cpu = hottest(sensor for chip in ("coretemp", "k8temp", "x86_pkg_temp", "cpu_thermal", "cpu-thermal")
                      for sensor in sensors.get(chip, ()))

    gpus = {}
    for vendor, chips in LOCAL_GPU_DRIVERS.items():
        temperature = hottest(sensor for chip in chips for sensor in sensors.get(chip, ())
                              if sensor.label.lower() in ("", "edge", "pkg", "gpu"))
        if temperature is not None:
            gpus[vendor] = temperature
    return cpu, gpus


def docker_rows(*args, timeout=3):
    out, err = cmd("docker", *args, "--format", "{{json .}}", timeout=timeout)
    if err:
        return None, err
    try:
        rows = [json.loads(line) for line in out.splitlines() if line.strip()]
        if all(isinstance(row, dict) for row in rows):
            return rows, None
    except ValueError:
        pass
    return None, "Unexpected Docker response"


def docker_info():
    return docker_rows("ps", "-a")


def docker_stats():
    return docker_rows("stats", "--no-stream", timeout=6)


class HttpResult(NamedTuple):
    status: Optional[int]
    elapsed_ms: int
    error: str = ""


def http_check(endpoint):
    connection_type = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
    connection = connection_type(endpoint.hostname, endpoint.port or connection_type.default_port, timeout=3)
    target = quote(endpoint.path or "/", safe="!$&'()*+,;=:@/%")
    if endpoint.query:
        target += "?" + quote(endpoint.query, safe="!$&'()*+,;=:@/?%")
    started = time.monotonic()
    try:
        connection.request("GET", target, headers={"Connection": "close"})
        with connection.getresponse() as response:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            return HttpResult(response.status, elapsed_ms)
    except TimeoutError:
        error = "TIMEOUT"
    except ssl.SSLError:
        error = "TLS ERR"
    except (OSError, HTTPException, UnicodeError):
        error = "NO RESP"
    finally:
        connection.close()
    return HttpResult(None, round((time.monotonic() - started) * 1000), error)


def http_state(result):
    if result is None:
        return "WAITING", MUTED
    if result.status is None:
        return f"{result.error} {result.elapsed_ms} ms", RED
    status = result.status
    if 200 <= status < 300:
        color = GREEN
    elif 300 <= status < 400:
        color = GOLD
    else:
        color = RED
    return f"{status} {result.elapsed_ms} ms", color


def service_states(rows, services):
    result = []
    for label, aliases in services:
        if rows is None:
            result.append((label, "UNKNOWN", MUTED))
            continue
        patterns = [re.compile(r"(?<![a-z0-9])" + re.escape(a.lower()) + r"(?![a-z0-9])") for a in aliases]
        matches = [r for r in rows if any(p.search((r.get("Names", "") + " " + r.get("Image", "")).lower()) for p in patterns)]
        good = sum(container_status(row)[1] == 2 for row in matches)
        total = len(matches)
        if not total:
            state, color = "NOT FOUND", MUTED
        elif good == total:
            state, color = f"UP {good}/{total}", GREEN
        elif good:
            state, color = f"PARTIAL {good}/{total}", GOLD
        else:
            state, color = f"NOT READY 0/{total}", RED
        result.append((label, state, color))
    return result


def default_interface():
    try:
        routes = []
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            p = line.split()
            if len(p) >= 8 and p[1] == "00000000" and int(p[3], 16) & 1:
                routes.append((int(p[6]), p[0]))
        if routes:
            return min(routes)[1]
    except (OSError, ValueError):
        pass
    for name, stat in psutil.net_if_stats().items():
        if stat.isup and not name.startswith(("lo", "docker", "br-", "veth", "tailscale")):
            return name
    return None


def rate(n):
    for unit in ("B/s", "KiB/s", "MiB/s", "GiB/s"):
        if n < 1024 or unit == "GiB/s":
            return f"{n:.1f} {unit}"
        n /= 1024


def gib(n):
    return f"{n / 1024**3:.1f} GiB"


def uptime():
    minutes = int(max(0, time.time() - psutil.boot_time()) / 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return f"{days}d {hours:02}h {minutes:02}m"


def text(value, color=MUTED):
    return Text(str(value), style=color, overflow="ellipsis")


def line(value, color=MUTED):
    return Text(str(value), style=color, overflow="ellipsis", no_wrap=True)


def scroll_window(rows, offset, limit):
    offset = min(offset, max(0, len(rows) - limit))
    return rows[offset:offset + limit], offset


def panel(title, content, ascii_mode=False):
    return Panel(content, title=Text(title, style=CYAN), title_align="left", box=box.ASCII if ascii_mode else box.ROUNDED,
                 border_style=BORDER, style=f"on {BG}", padding=(0, 1))


@contextmanager
def keyboard_input():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        yield None
        return
    fd = sys.stdin.fileno()
    try:
        original = termios.tcgetattr(fd)
        tty.setcbreak(fd)
    except (OSError, termios.error):
        yield None
        return
    try:
        yield fd
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, original)


class Graph:
    """Multi-line area chart; no fake history or decorative data."""
    def __init__(self, values, color, height, ceiling=None, ascii_mode=False, floor=0):
        self.values = list(values)
        self.color, self.height, self.ceiling, self.ascii = color, height, ceiling, ascii_mode
        self.floor = floor

    def __rich_console__(self, console, options):
        w = max(1, options.max_width)
        h = max(1, self.height)
        if not self.values:
            yield text("Waiting for samples ...")
            return
        data = self.values
        # Preserve peaks when more samples exist than columns.
        if len(data) > w:
            buckets = (data[i * len(data) // w:(i + 1) * len(data) // w] for i in range(w))
            data = [max((v for v in bucket if v is not None), default=None) for bucket in buckets]
        ceiling = self.ceiling if self.ceiling is not None else max((v for v in data if v is not None), default=self.floor)
        scale = max(1, ceiling - self.floor)
        levels = [min(h * 8, max(0, round((v - self.floor) / scale * h * 8))) if v is not None else 0 for v in data]
        glyphs = " .:-=+*#@" if self.ascii else " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
        for y in reversed(range(h)):
            row = Text(" " * (w - len(levels)), style=self.color)
            for v in levels:
                level = min(8, max(0, v - y * 8))
                row.append(glyphs[level])
            yield row


class Dashboard:
    def __init__(self, args):
        self.args = args
        self.disk_warn = getattr(args, "disk_warn", DEFAULT_WARN)
        self.cpu_warn = getattr(args, "cpu_warn", DEFAULT_WARN)
        self.gpu_warn = getattr(args, "gpu_warn", DEFAULT_WARN)
        self.interface = args.interface or default_interface()
        self.network = None
        self.last_net = None
        self.rx = self.tx = 0.0
        self.rx_history, self.tx_history, self.gpu_history = (deque(maxlen=HISTORY_SIZE) for _ in range(3))
        self.temp_history = {label: deque(maxlen=HISTORY_SIZE) for label in ("CPU", "NVIDIA", *LOCAL_GPU_DRIVERS)}
        self.gpu, self.gpu_error = None, None
        self.has_nvidia = False
        self.rows, self.docker_error = None, "Waiting for Docker"
        self.metrics, self.metrics_error = None, None
        self.traffic = None
        self.traefik_log = getattr(args, "traefik_log", TRAEFIK_LOG)
        self.container_offset = self.traffic_offset = 0
        self.http_results = dict.fromkeys(getattr(args, "http_checks", ()))
        self.cpu = None
        psutil.cpu_percent(None)
        self.sample_local(first=True)
        try:
            self.os_name = platform.freedesktop_os_release().get("PRETTY_NAME", "Linux")
        except OSError:
            self.os_name = "Linux"

    def sample_local(self, first=False):
        if not first:
            self.cpu = psutil.cpu_percent(None)
        self.cpu_temp, self.local_gpu_temps = hardware_temperatures()
        self.temp_history["CPU"].append(self.cpu_temp)
        for vendor in LOCAL_GPU_DRIVERS:
            self.temp_history[vendor].append(self.local_gpu_temps.get(vendor))
        self.mem = psutil.virtual_memory()
        self.disk = psutil.disk_usage(self.args.disk)
        now = time.monotonic()
        self.network = (psutil.net_io_counters(pernic=True) or {}).get(self.interface)
        if self.network and self.last_net:
            old, then = self.last_net
            elapsed = max(now - then, 0.001)
            self.rx = max(0, self.network.bytes_recv - old.bytes_recv) / elapsed
            self.tx = max(0, self.network.bytes_sent - old.bytes_sent) / elapsed
            self.rx_history.append(self.rx)
            self.tx_history.append(self.tx)
        self.last_net = (self.network, now) if self.network else None
        if not self.network:
            self.rx_history.clear()
            self.tx_history.clear()
            self.rx = self.tx = 0.0

    def accept_gpu(self, result):
        self.gpu, self.gpu_error = result
        self.has_nvidia = self.gpu is not None or nvidia_present()
        if self.gpu and self.gpu["usage"] is not None:
            self.gpu_history.append(self.gpu["usage"])
        if not self.has_nvidia:
            self.gpu_history.clear()
            self.temp_history["NVIDIA"].clear()
        else:
            self.temp_history["NVIDIA"].append(self.gpu["temp"] if self.gpu else None)

    def accept_docker(self, result):
        self.rows, self.docker_error = result

    def accept_stats(self, result):
        self.metrics, self.metrics_error = result

    def accept_traffic(self, result):
        self.traffic = result

    def accept_http(self, label, result):
        self.http_results[label] = result

    def handle_key(self, key):
        if key == ord("j"):
            self.container_offset += 1
        elif key == ord("k"):
            self.container_offset = max(0, self.container_offset - 1)
        elif key == ord("n"):
            self.traffic_offset += 1
        elif key == ord("p"):
            self.traffic_offset = max(0, self.traffic_offset - 1)

    def meter(self, label, value, detail, color, width, alert=None):
        if alert:
            width = max(1, width - len(alert))
        value_text = "  N/A" if value is None else f"{value:5.1f}%"
        fill = 0 if value is None else round(max(0, min(100, value)) * width / 100)
        row = Text(f"{label:<5}", style=MUTED)
        row.append(("#" if self.args.ascii else "\u2588") * fill, style=color)
        row.append(("-" if self.args.ascii else "\u2591") * (width - fill), style="#34515c")
        row.append("  " + value_text, style=color)
        if alert:
            row.append("  " + alert, style=color)
        if not detail:
            return row
        description = text("     " + detail)
        description.no_wrap = True
        return Group(row, description)

    def temperature(self, value):
        if value is None:
            return "N/A"
        unit = "C" if self.args.ascii else "°C"
        return f"{value:.1f} {unit}"

    def temperature_trend(self, label, value, history, limit):
        hot = value is not None and value >= limit
        reading = f"{label} {self.temperature(value)}"
        if hot:
            reading += " HOT"
        current = text(reading, RED if hot else MUTED)
        values = [sample for sample in history if sample is not None]
        if not values:
            return current

        peak = max(values)
        current.append_text(text(f" | MAX {self.temperature(peak)}"))
        floor = min(values) - 2
        graph = Graph(history, RED if hot else CYAN, 1, ceiling=max(peak, floor + 10), ascii_mode=self.args.ascii, floor=floor)
        trend = Table.grid(expand=True, padding=(0, 1))
        trend.add_column(no_wrap=True)
        trend.add_column(ratio=1)
        trend.add_row(current, graph)
        return trend

    def traffic_summary(self):
        if self.traffic is None or self.traffic.issue:
            return text("TRAEFIK waiting for log" if self.traffic is None else "TRAEFIK log unavailable", GOLD)
        prefix = ">=" if self.traffic.partial else ""
        summary = text(f"Last 60s  {prefix}{self.traffic.requests} req  ")
        summary.append(f"{prefix}{self.traffic.errors} 5xx", style=RED if self.traffic.errors else MUTED)
        return summary

    def header(self):
        title = Text(f"{self.args.title} // DEVOPS COMMAND CENTER", style=f"bold {CYAN}")
        title.append("  LIVE", style=GREEN)
        columns = Table.grid(expand=True)
        columns.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        columns.add_column(no_wrap=True, justify="right")
        columns.add_row(title, text("j/k Containers   n/p Traefik   q Quit"))
        return Panel(columns, box=box.ASCII if self.args.ascii else box.ROUNDED,
                     border_style=BORDER, style=f"on {BG}", padding=(0, 1))

    def container_panel(self, containers, states, checks, height):
        problems = sum(item.priority == 0 for item in containers)
        if self.rows is None:
            info = line("Docker unavailable", GOLD)
        else:
            info = line(f"{len(containers)} containers  |  ")
            info.append(f"{problems} {'problem' if problems == 1 else 'problems'}", style=RED if problems else MUTED)
        if states:
            up = sum(status.startswith("UP ") for _, status, _ in states)
            info.append(f"  |  {up}/{len(states)} services up", style=GREEN if up == len(states) else GOLD)
        if self.metrics_error and self.rows is not None:
            info.append("  |  Stats unavailable", style=GOLD)

        colors = (RED, GOLD, GREEN, MUTED)
        docker_rows = [(text(item.project), text(item.name, "#d6eeee"), text(item.status, colors[item.priority]),
                        text(item.cpu), text(item.memory), text(item.rx), text(item.tx)) for item in containers]
        service_rows = [(text(group), text(name, color), text(status, color), "", "", "", "")
                        for group, entries in (("HTTP", checks), ("Service", states)) for name, status, color in entries]
        limit = height - 2
        lead = problems or int(bool(docker_rows) and len(service_rows) >= limit)
        entries = docker_rows[:lead] + service_rows + docker_rows[lead:]
        if not entries:
            message = self.docker_error if self.rows is None else "No containers in the active Docker context"
            return Group(info, line(visible_text(message or "Docker unavailable"), GOLD))

        rows, self.container_offset = scroll_window(entries, self.container_offset, limit)
        if len(rows) < len(entries):
            info.append(f"  |  {self.container_offset + 1}-{self.container_offset + len(rows)}/{len(entries)} rows")
        table = Table(box=None, expand=True, pad_edge=False, padding=(0, 1), header_style=CYAN)
        table.add_column("GROUP", ratio=1, no_wrap=True, overflow="ellipsis")
        table.add_column("NAME", ratio=2, no_wrap=True, overflow="ellipsis")
        status_width = max(10, min(15, max(row[2].cell_len for row in entries)))
        table.add_column("STATUS", width=status_width, no_wrap=True, overflow="ellipsis")
        for label, width in (("CPU", 7), ("RAM", 9), ("RX TOTAL", 8), ("TX TOTAL", 8)):
            table.add_column(label, width=width, justify="right", no_wrap=True, overflow="ellipsis")
        for row in rows:
            table.add_row(*row)
        return Group(info, table)

    def traefik_panel(self, width, height):
        summary = self.traffic_summary()
        if self.traffic is None:
            return summary
        if self.traffic.issue:
            return Group(line(self.traffic.issue, GOLD), text("Enable Requests in Dokploy or set --traefik-log."),
                         text(visible_text(self.traefik_log)))
        if not self.traffic.recent:
            return Group(summary, text("No requests recorded yet"))

        compact = width < 54
        limit = (height - 2) // (2 if compact else 1)
        rows, self.traffic_offset = scroll_window(self.traffic.recent, self.traffic_offset, limit)
        position = f"{self.traffic_offset + 1}-{self.traffic_offset + len(rows)}/{len(self.traffic.recent)} shown"
        if compact:
            items = [summary, line(position)]
            for request in rows:
                stamp, elapsed, color = self.request_display(request)
                title = line(f"{request.status or '-'}  {request.method} {request.path}", color)
                details = Table.grid(expand=True, padding=(0, 1))
                details.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
                details.add_column(justify="right", no_wrap=True)
                details.add_row(text(f"{stamp} {request.host}"), text(f"{elapsed} ms" if elapsed != "-" else "-"))
                items.extend((title, details))
            return Group(*items)

        summary.append(f"  |  {position}")
        summary.no_wrap = True
        table = Table(box=None, expand=True, pad_edge=False, padding=(0, 1), header_style=CYAN)
        table.add_column("TIME", width=8, no_wrap=True)
        table.add_column("HOST", ratio=2, no_wrap=True, overflow="ellipsis")
        table.add_column("METHOD", width=8, no_wrap=True)
        table.add_column("PATH", ratio=3, no_wrap=True, overflow="ellipsis")
        table.add_column("HTTP", width=4, justify="right", no_wrap=True)
        table.add_column("MS", width=9, justify="right", no_wrap=True)
        for request in rows:
            stamp, elapsed, color = self.request_display(request)
            table.add_row(text(stamp), text(request.host), text(request.method),
                          text(request.path, "#d6eeee"), text(request.status or "-", color), text(elapsed))
        return Group(summary, table)

    @staticmethod
    def request_display(request):
        stamp = datetime.fromtimestamp(request.started).strftime("%H:%M:%S")
        elapsed = f"{request.elapsed_ms:.1f}" if request.elapsed_ms is not None else "-"
        color = RED if request.status >= 500 else GOLD if request.status >= 400 else GREEN if request.status >= 200 else MUTED
        return stamp, elapsed, color

    def system_panel(self, width, height, compact):
        bw = max(6, min(55, width - 18))
        cpu_detail = f"{psutil.cpu_count(logical=True)} logical cores"
        ram_detail = f"{gib(self.mem.total - self.mem.available)} / {gib(self.mem.total)}"
        disk_detail = f"{gib(self.disk.used)} / {gib(self.disk.total)} | {self.args.disk}"
        disk_color, disk_alert = GOLD, None
        if self.disk.percent >= self.disk_warn:
            disk_alert = f"DISK ALERT {self.disk_warn:g}%"
            disk_color = RED
        if not compact and disk_alert:
            disk_detail = f"{disk_alert} | {disk_detail}"
        meters = [self.meter("CPU", self.cpu, None if compact else cpu_detail, CYAN, bw),
                  self.temperature_trend("TEMP", self.cpu_temp, self.temp_history["CPU"], self.cpu_warn),
                  self.meter("RAM", self.mem.percent, None if compact else ram_detail, BLUE, bw),
                  self.meter("SSD", self.disk.percent, None if compact else disk_detail, disk_color, bw,
                             alert=disk_alert if compact else None)]
        used_lines = 4 if compact else 7
        local = []
        for vendor in LOCAL_GPU_DRIVERS:
            history = self.temp_history[vendor]
            if any(value is not None for value in history):
                local.append(self.temperature_trend(f"GPU TEMP {vendor}", self.local_gpu_temps.get(vendor),
                                                   history, self.gpu_warn))
        if self.gpu:
            g = self.gpu
            def fmt(key, unit):
                return f"{g[key]:.0f}{unit}" if g[key] is not None else "N/A"
            spare = height - used_lines - len(local) - 2
            gpu = [self.meter("GPU", g["usage"], None, PURPLE, bw)]
            if spare >= 1:
                gpu.append(line(g["name"], "bold #d6eeee"))
            gpu.append(self.temperature_trend("GPU TEMP", g["temp"], self.temp_history["NVIDIA"], self.gpu_warn))
            if spare >= 2:
                gpu.append(line(f"VRAM {fmt('used', ' MiB')} / {fmt('total', ' MiB')} | POWER {fmt('power', ' W')}"))
            if spare >= 3:
                trend = Table.grid(expand=True, padding=(0, 1))
                trend.add_column(no_wrap=True)
                trend.add_column(ratio=1)
                trend.add_row(text("GPU utilization history"), Graph(self.gpu_history, PURPLE, 1, ceiling=100,
                                                                       ascii_mode=self.args.ascii))
                gpu.append(trend)
            meters.extend(gpu)
        elif self.has_nvidia:
            meters.append(line(f"NVIDIA unavailable | {visible_text(self.gpu_error or 'No data')}", GOLD))
            meters.append(self.temperature_trend("GPU TEMP", None, self.temp_history["NVIDIA"], self.gpu_warn))
        return Group(*meters, *local)

    def network_panel(self, height):
        if not self.network:
            return line(f"Interface unavailable: {self.interface or 'auto'}", GOLD)
        total_history = [rx + tx for rx, tx in zip(self.rx_history, self.tx_history)]
        readings = line(f"RX {rate(self.rx)}   TX {rate(self.tx)}", CYAN)
        peak = f"Peak {rate(max(total_history, default=0))}"
        if height > 1:
            return Group(line(f"{self.interface} | RX + TX | auto scale"),
                         Graph(total_history, CYAN, height - 3, ascii_mode=self.args.ascii), readings, line(peak))
        if not total_history:
            return readings
        inline = Table.grid(expand=True, padding=(0, 1))
        inline.add_column(no_wrap=True, overflow="ellipsis")
        inline.add_column(ratio=1)
        readings.append(f"   {peak}", style=MUTED)
        inline.add_row(readings, Graph(total_history, CYAN, 1, ascii_mode=self.args.ascii))
        return inline

    def render(self, width, height):
        layout = Layout()
        def card(title, content):
            return panel(title, content, self.args.ascii)
        if width < 80 or height < 24:
            layout.update(card("DEVOPS // TERMINAL SIZE", text("Use at least 80 columns x 24 rows. Recommended: 120 x 35 or larger. Ctrl+C to exit.")))
            return layout
        compact = height < 32
        side_network = width >= 120
        top_size = 10 if compact else max(16, min(21, (height - 7) * 2 // 5))
        bottom_size = height - 7 - top_size
        layout.split_column(Layout(self.header(), size=3), Layout(name="top", size=top_size),
                            Layout(name="bottom", size=bottom_size), Layout(name="foot", size=4))
        system_ratio, traffic_ratio = (1, 1) if side_network else (3, 2)
        layout["top"].split_row(Layout(name="system", ratio=system_ratio), Layout(name="traffic", ratio=traffic_ratio))
        layout["bottom"].split_row(Layout(name="containers", ratio=2), Layout(name="network", visible=side_network))
        system_width = width * system_ratio // (system_ratio + traffic_ratio)
        layout["system"].update(card("SYSTEM TELEMETRY", self.system_panel(system_width - 4, top_size - 2, compact)))
        layout["traffic"].update(card("TRAEFIK REQUESTS", self.traefik_panel(width - system_width - 4, top_size - 2)))
        states = service_states(self.rows, self.args.services)
        checks = [(label, *http_state(result)) for label, result in self.http_results.items()]
        containers = container_list(self.rows, self.metrics)
        layout["containers"].update(card("CONTAINERS & SERVICES", self.container_panel(containers, states, checks, bottom_size - 2)))
        if side_network:
            layout["network"].update(card("NETWORK ACTIVITY", self.network_panel(bottom_size - 2)))
        if any(color in (GOLD, RED) for _, _, color in checks):
            status, color = "CHECK HTTP ENDPOINTS", GOLD
        elif self.docker_error:
            status, color = "DOCKER UNAVAILABLE", GOLD
        elif all(s.startswith("UP ") for _,s,_ in states):
            status, color = "WATCHED CONTAINERS UP", GREEN
        else:
            status, color = "CHECK WATCHED CONTAINERS", GOLD
        foot = Table.grid(expand=True)
        foot.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        foot.add_column(ratio=2, justify="center", no_wrap=True)
        foot.add_column(ratio=1, justify="right", no_wrap=True)
        stamp = text(datetime.now().strftime("%H:%M:%S"), "bold " + CYAN)
        if side_network:
            foot.add_row(stamp, text(status, color), text(self.os_name))
            foot.add_row(text(socket.gethostname()), text("UPTIME " + uptime()), text("q or Ctrl+C to exit"))
            layout["foot"].update(card("SYSTEM CLOCK", foot))
        else:
            stamp.append("  " + socket.gethostname(), style=MUTED)
            foot.add_row(stamp, text(status, color), text("UPTIME " + uptime()))
            layout["foot"].update(card("SYSTEM CLOCK & NETWORK", Group(foot, self.network_panel(1))))
        return layout


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--title", default="ISAI")
    p.add_argument("--interface", help="Network interface (default: detect default IPv4 route)")
    p.add_argument("--disk", default="/")
    p.add_argument("--gpu", type=int, default=0)
    p.add_argument("--interval", type=float, default=1.0, help="Local metrics interval, seconds")
    p.add_argument("--external-interval", type=float, default=5.0, help="GPU, Docker, HTTP and Traefik polling interval")
    p.add_argument("--traefik-log", type=Path, default=TRAEFIK_LOG, metavar="PATH", help="Path to the Traefik JSON access log")
    p.add_argument("--service", action="append", metavar="LABEL=ALIAS[,ALIAS]", help="Repeat to replace the default service list")
    p.add_argument("--http-check", action="append", metavar="LABEL=URL", help="Repeat to check HTTP(S) status and latency")
    p.add_argument("--disk-warn", type=float, default=DEFAULT_WARN, metavar="PERCENT", help="Disk usage alert threshold (default: %(default)s%%)")
    p.add_argument("--cpu-warn", type=float, default=DEFAULT_WARN, metavar="CELSIUS", help="CPU temperature alert threshold (default: %(default)s C)")
    p.add_argument("--gpu-warn", type=float, default=DEFAULT_WARN, metavar="CELSIUS", help="GPU temperature alert threshold (default: %(default)s C)")
    p.add_argument("--ascii", action="store_true", help="Use ASCII chart bars for limited console fonts")
    p.add_argument("--once", action="store_true", help="Print one real snapshot and exit")
    a = p.parse_args(argv)
    if not all(isfinite(n) for n in (a.interval, a.external_interval)) or a.interval < 0.25 or a.external_interval < 1:
        p.error("Intervals must be >= 0.25 and >= 1 second, respectively")
    if not 0 <= a.disk_warn <= 100:
        p.error("--disk-warn must be between 0 and 100")
    if not all(isfinite(n) and n >= 0 for n in (a.cpu_warn, a.gpu_warn)):
        p.error("Temperature thresholds must be finite and >= 0")
    a.services = []
    for item in a.service or DEFAULT_SERVICES:
        label, sep, aliases = item.partition("=")
        aliases = [v.strip() for v in aliases.split(",") if v.strip()]
        if not sep or not label.strip() or not aliases:
            p.error("--service requires LABEL=ALIAS[,ALIAS]")
        a.services.append((label.strip(), aliases))
    a.http_checks = {}
    for item in a.http_check or ():
        label, sep, address = item.partition("=")
        label, address = label.strip(), address.strip()
        try:
            endpoint = urlsplit(address)
            port = endpoint.port
        except ValueError:
            p.error("--http-check requires LABEL=http(s)://HOST[:PORT][/PATH]")
        if (not sep or not label or endpoint.scheme not in ("http", "https") or not endpoint.hostname
                or endpoint.username is not None or port == 0 or any(c.isspace() or not c.isprintable() for c in address)):
            p.error("--http-check requires LABEL=http(s)://HOST[:PORT][/PATH] without credentials or whitespace")
        if label in a.http_checks:
            p.error("--http-check labels must be unique")
        a.http_checks[label] = endpoint
    return a


def main():
    args = parse_args()
    console = Console()
    app = Dashboard(args)
    pollers = {
        app.accept_gpu: partial(gpu_info, args.gpu),
        app.accept_docker: docker_info,
        app.accept_stats: docker_stats,
        app.accept_traffic: partial(traefik_info, args.traefik_log),
    }
    for label, endpoint in args.http_checks.items():
        pollers[partial(app.accept_http, label)] = partial(http_check, endpoint)
    with ThreadPoolExecutor(max_workers=min(len(pollers), 8)) as pool:
        jobs = {accept: pool.submit(sample) for accept, sample in pollers.items()}
        if args.once:
            time.sleep(max(0.25, args.interval))
            app.sample_local()
            for accept, future in jobs.items():
                accept(future.result())
            console.print(app.render(max(80, console.width), max(24, console.height)))
            return
        next_external = time.monotonic() + args.external_interval
        next_local = time.monotonic()
        try:
            with keyboard_input() as keyboard, Live(console=console, screen=True, auto_refresh=False) as live:
                while True:
                    now = time.monotonic()
                    if now >= next_local:
                        app.sample_local()
                        next_local = now + args.interval
                    for accept, future in list(jobs.items()):
                        if future.done():
                            accept(future.result())
                            del jobs[accept]
                    if now >= next_external:
                        for accept, sample in pollers.items():
                            if accept not in jobs:
                                jobs[accept] = pool.submit(sample)
                        next_external = now + args.external_interval
                    live.update(app.render(console.width, console.height), refresh=True)
                    wait = max(0, min(next_local, next_external) - time.monotonic())
                    if jobs:
                        wait = min(wait, 1)
                    if keyboard is None:
                        time.sleep(wait)
                    elif select([keyboard], [], [], wait)[0]:
                        keys = os.read(keyboard, 256)
                        if b"q" in keys:
                            break
                        if not keys:
                            keyboard = None
                        for key in keys:
                            app.handle_key(key)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
