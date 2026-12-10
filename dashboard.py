#!/usr/bin/env python3
"""Read-only, full-screen Linux DevOps dashboard."""
import argparse
import csv
import json
import platform
import re
import socket
import subprocess
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import psutil
from rich import box
from rich.console import Console, Group
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

BG = "#0c1922"
BORDER = "#315660"
CYAN = "#50ddd5"
MUTED = "#91a9b8"
GREEN = "#76dfa5"
BLUE = "#71b4fb"
GOLD = "#e9c272"
PURPLE = "#b59af5"
RED = "#ff7878"
DEFAULT_SERVICES = ["Dokploy=dokploy", "PostgreSQL=postgres,postgresql", "Redis=redis", "Gitea=gitea", "MinIO=minio", "Qdrant=qdrant"]


def cmd(*args):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=3, check=False)
        return (p.stdout, None) if p.returncode == 0 else ("", p.stderr.strip() or f"exit {p.returncode}")
    except (OSError, subprocess.TimeoutExpired) as e:
        return "", str(e)


def number(value):
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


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


def docker_info():
    out, err = cmd("docker", "ps", "-a", "--format", "{{json .}}")
    if err:
        return None, err
    try:
        return [json.loads(line) for line in out.splitlines() if line.strip()], None
    except ValueError:
        return None, "Unexpected Docker response"


def service_states(rows, services):
    result = []
    for label, aliases in services:
        if rows is None:
            result.append((label, "UNKNOWN", MUTED))
            continue
        patterns = [re.compile(r"(?<![a-z0-9])" + re.escape(a.lower()) + r"(?![a-z0-9])") for a in aliases]
        matches = [r for r in rows if any(p.search((r.get("Names", "") + " " + r.get("Image", "")).lower()) for p in patterns)]
        # Running is not proof of application readiness; health is used when reported.
        def ready(r):
            state = r.get("State", "").lower()
            status = r.get("Status", "").lower()
            return state == "running" and "unhealthy" not in status and "health: starting" not in status
        good = sum(ready(r) for r in matches)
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


def panel(title, content, ascii_mode=False):
    return Panel(content, title=Text(title, style=CYAN), title_align="left", box=box.ASCII if ascii_mode else box.ROUNDED,
                 border_style=BORDER, style=f"on {BG}", padding=(0, 1))


class Graph:
    """Multi-line area chart; no fake history or decorative data."""
    def __init__(self, values, color, height, ceiling=None, ascii_mode=False):
        self.values = list(values)
        self.color, self.height, self.ceiling, self.ascii = color, height, ceiling, ascii_mode

    def __rich_console__(self, console, options):
        w = max(1, options.max_width)
        h = max(1, self.height)
        if not self.values:
            yield text("Waiting for samples ...")
            return
        data = self.values[-w:]
        # Preserve peaks when more samples exist than columns.
        if len(self.values) > w:
            data = [max(self.values[i * len(self.values)//w:(i+1)*len(self.values)//w]) for i in range(w)]
        scale = max(1, self.ceiling if self.ceiling is not None else max(data))
        levels = [min(h * 8, max(0, round(v / scale * h * 8))) for v in data]
        glyphs = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
        for y in reversed(range(h)):
            row = Text(" " * (w - len(levels)), style=self.color)
            for v in levels:
                level = min(8, max(0, v - y * 8))
                row.append((" " if level == 0 else "." if level < 4 else "#") if self.ascii else glyphs[level])
            yield row


class Dashboard:
    def __init__(self, args):
        self.args = args
        self.interface = args.interface or default_interface()
        self.network = None
        self.last_net = None
        self.rx = self.tx = 0.0
        self.rx_history, self.tx_history, self.gpu_history = (deque(maxlen=120) for _ in range(3))
        self.gpu, self.gpu_error = None, "Waiting for NVIDIA"
        self.rows, self.docker_error = None, "Waiting for Docker"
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
        if self.gpu and self.gpu["usage"] is not None:
            self.gpu_history.append(self.gpu["usage"])

    def accept_docker(self, result):
        self.rows, self.docker_error = result

    def meter(self, label, value, detail, color, width):
        value_text = "  N/A" if value is None else f"{value:5.1f}%"
        fill = 0 if value is None else round(max(0, min(100, value)) * width / 100)
        row = Text(f"{label:<5}", style=MUTED)
        row.append(("#" if self.args.ascii else "\u2588") * fill, style=color)
        row.append(("-" if self.args.ascii else "\u2591") * (width - fill), style="#34515c")
        row.append("  " + value_text, style=color)
        return Group(row, text("     " + detail))

    def render(self, width, height):
        layout = Layout()
        def card(title, content):
            return panel(title, content, self.args.ascii)
        if width < 80 or height < 24:
            layout.update(card("DEVOPS // TERMINAL SIZE", text("Use at least 80 columns x 24 rows. Recommended: 120 x 35 or larger. Ctrl+C to exit.")))
            return layout
        compact = height < 32
        top_size = 10 if compact else max(13, (height - 7) * 45 // 100)
        bottom_size = height - 7 - top_size
        layout.split_column(Layout(name="head", size=3), Layout(name="top", size=top_size), Layout(name="bottom", size=bottom_size), Layout(name="foot", size=4))
        layout["top"].split_row(Layout(name="system", ratio=3), Layout(name="gpu", ratio=2))
        layout["bottom"].split_row(Layout(name="services", ratio=2), Layout(name="network", ratio=3))
        title = Text(f"{self.args.title} // DEVOPS COMMAND CENTER", style=f"bold {CYAN}")
        title.append("   " + ("*" if self.args.ascii else "\u25cf") + " LIVE", style=GREEN)
        layout["head"].update(Panel(title, box=box.ASCII if self.args.ascii else box.ROUNDED, border_style=BORDER, style=f"on {BG}", padding=(0,1)))
        gpu_usage = self.gpu["usage"] if self.gpu else None
        bw = max(6, min(55, width * 3 // 5 - 22))
        meters = [self.meter("CPU", self.cpu, f"{psutil.cpu_count(logical=True)} logical cores", CYAN, bw),
                  self.meter("RAM", self.mem.percent, f"{gib(self.mem.total - self.mem.available)} / {gib(self.mem.total)}", BLUE, bw),
                  self.meter("SSD", self.disk.percent, f"{gib(self.disk.used)} / {gib(self.disk.total)} | {self.args.disk}", GOLD, bw),
                  self.meter("GPU", gpu_usage, "NVIDIA utilization", PURPLE, bw)]
        if compact:
            meters = [m.renderables[0] for m in meters]
        layout["system"].update(card("01 / SYSTEM TELEMETRY", Group(*meters)))
        if self.gpu:
            g = self.gpu
            def fmt(key, unit):
                return f"{g[key]:.0f}{unit}" if g[key] is not None else "N/A"
            gpu_body = Group(text(g["name"], "bold #d6eeee"), text(f"VRAM {fmt('used', ' MiB')} / {fmt('total', ' MiB')}"),
                             Graph(self.gpu_history, PURPLE, max(1, top_size-6), ceiling=100, ascii_mode=self.args.ascii),
                             text(f"TEMP {fmt('temp', ' C')}   POWER {fmt('power', ' W')}"))
        else:
            gpu_body = Group(text("NVIDIA unavailable", GOLD), text(self.gpu_error or "No data"))
        layout["gpu"].update(card("02 / GPU ENGINE", gpu_body))
        states = service_states(self.rows, self.args.services)
        table = Table.grid(expand=True)
        table.add_column(ratio=1, no_wrap=True, overflow="ellipsis")
        table.add_column(justify="right", no_wrap=True)
        visible = bottom_size - 2
        overflow = len(states) > visible
        for name, status, color in states[:visible-1 if overflow else visible]:
            table.add_row(text(("* " if self.args.ascii else "\u25cf ") + name, color), text(status, color))
        if overflow:
            table.add_row(text(f"+{len(states) - visible + 1} more; resize"), text(""))
        layout["services"].update(card("03 / SERVICE STATUS", table))
        if self.network:
            total_history = [a+b for a,b in zip(self.rx_history, self.tx_history)]
            net_body = Group(text(f"{self.interface} | RX + TX | auto scale"),
                             Graph(total_history, CYAN, max(1, bottom_size-5), ascii_mode=self.args.ascii),
                             text(f"RX {rate(self.rx)}   TX {rate(self.tx)}", CYAN),
                             text(f"Peak {rate(max(total_history, default=0))}"))
        else:
            net_body = text(f"Interface unavailable: {self.interface or 'auto'}", GOLD)
        layout["network"].update(card("04 / NETWORK ACTIVITY", net_body))
        if self.docker_error:
            status, color = "DOCKER UNAVAILABLE", GOLD
        elif all(s.startswith("UP ") for _,s,_ in states):
            status, color = "WATCHED CONTAINERS UP", GREEN
        else:
            status, color = "CHECK WATCHED CONTAINERS", GOLD
        foot = Table.grid(expand=True)
        foot.add_column(ratio=1); foot.add_column(ratio=2, justify="center"); foot.add_column(ratio=2, justify="right")
        foot.add_row(text(datetime.now().strftime("%H:%M:%S"), "bold " + CYAN), text(status, color), text(self.os_name))
        foot.add_row(text(socket.gethostname()), text("UPTIME " + uptime()), text("Ctrl+C to exit"))
        layout["foot"].update(card("05 / SYSTEM CLOCK", foot))
        return layout


def parse_args():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--title", default="ISAI")
    p.add_argument("--interface", help="Network interface (default: detect default IPv4 route)")
    p.add_argument("--disk", default="/")
    p.add_argument("--gpu", type=int, default=0)
    p.add_argument("--interval", type=float, default=1.0, help="Local metrics interval, seconds")
    p.add_argument("--external-interval", type=float, default=5.0, help="GPU and Docker polling interval")
    p.add_argument("--service", action="append", metavar="LABEL=ALIAS[,ALIAS]", help="Repeat to replace the default service list")
    p.add_argument("--ascii", action="store_true", help="Use ASCII chart bars for limited console fonts")
    p.add_argument("--once", action="store_true", help="Print one real snapshot and exit")
    a = p.parse_args()
    if a.interval < 0.25 or a.external_interval < 1:
        p.error("Intervals must be >= 0.25 and >= 1 second, respectively")
    a.services = []
    for item in a.service or DEFAULT_SERVICES:
        label, sep, aliases = item.partition("=")
        aliases = [v.strip() for v in aliases.split(",") if v.strip()]
        if not sep or not label.strip() or not aliases:
            p.error("--service requires LABEL=ALIAS[,ALIAS]")
        a.services.append((label.strip(), aliases))
    return a


def main():
    args = parse_args()
    console = Console()
    app = Dashboard(args)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {"gpu": pool.submit(gpu_info, args.gpu), "docker": pool.submit(docker_info)}
        if args.once:
            time.sleep(max(0.25, args.interval))
            app.sample_local()
            app.accept_gpu(jobs["gpu"].result()); app.accept_docker(jobs["docker"].result())
            console.print(app.render(max(80, console.width), max(24, console.height)))
            return
        next_external = time.monotonic() + args.external_interval
        try:
            with Live(console=console, screen=True, auto_refresh=False) as live:
                while True:
                    now = time.monotonic()
                    app.sample_local()
                    for name, future in list(jobs.items()):
                        if future.done():
                            getattr(app, "accept_" + name)(future.result())
                            del jobs[name]
                    if now >= next_external:
                        if "gpu" not in jobs:
                            jobs["gpu"] = pool.submit(gpu_info, args.gpu)
                        if "docker" not in jobs:
                            jobs["docker"] = pool.submit(docker_info)
                        next_external = now + args.external_interval
                    live.update(app.render(console.width, console.height), refresh=True)
                    time.sleep(max(0, args.interval - (time.monotonic() - now)))
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
