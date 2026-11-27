#!/usr/bin/env python3
"""Status dashboard collector.

Samples this host, pings/probes the other hosts, checks the Docker
containers, applies the urgency rules, and writes one status.json for the
dashboard page. Standard library only. Read-only: it changes nothing it checks.

Run from cron every minute; each run takes SAMPLES samples, INTERVAL seconds apart.
"""
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request

OUT_DIR = os.environ.get("STATUS_OUT_DIR", "/opt/homeassistant/www/status-board")
STATE_FILE = os.environ.get("STATUS_STATE", "/opt/status-board/state.json")
SECRETS = os.environ.get("STATUS_SECRETS", "/opt/status-board/secrets.env")
WORKSTATION_REPORT = os.environ.get("STATUS_WORKSTATION_REPORT", "/opt/status-board/inbox/workstation.json")
WORKSTATION_STALE = 180     # seconds before the workstation report counts as missing
WIFI_TOP = 20
POOL_WARN, POOL_CRIT = 80, 90
SAMPLES = 2
INTERVAL = 30
HISTORY = 40          # points kept for sparklines
EVENTS = 12           # recent events kept

# name, address, probe, critical. probe is "icmp" or "tcp:<port>".
HOSTS = [
    {"id": "gate", "name": "firewall", "role": "FortiGate", "addr": "192.0.2.1", "probe": "icmp", "critical": True},
    {"id": "workstation", "name": "workstation", "role": "Hyper-V host", "addr": "192.0.2.44", "probe": "icmp", "critical": True},
    {"id": "vault", "name": "nas", "role": "NAS", "addr": "198.51.100.10", "probe": "icmp", "critical": True},
    {"id": "office", "name": "office-vm", "role": "Business VM", "addr": "203.0.113.2", "probe": "tcp:22", "critical": False},
]
INTERNET = "1.1.1.1"

# Containers that should always be running.
CONTAINERS = [
    ("homeassistant", "Home Assistant"),
    ("home-agent", "Home AI agent"),
    ("infra-agent", "Infra AI agent"),
    ("n8n", "n8n"),
    ("matter-server", "Matter server"),
]

# Thresholds. "sustained" counts consecutive samples (one sample ~ 30 s).
DISK_WARN, DISK_CRIT = 80, 90
MEM_WARN = 90
CPU_WARN, CPU_CRIT = 75, 90
CPU_WARN_N, CPU_CRIT_N = 6, 10
DOWN_N = 2
RTT_WARN = 150


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def cpu_times():
    with open("/proc/stat") as f:
        parts = f.readline().split()[1:]
    vals = [int(v) for v in parts]
    idle = vals[3] + vals[4]
    return idle, sum(vals)


def mem_pct():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":")
            info[k] = int(v.split()[0])
    return round(100 * (1 - info["MemAvailable"] / info["MemTotal"]), 1)


def disk_pct(path="/"):
    u = shutil.disk_usage(path)
    return round(100 * u.used / u.total, 1)


def uptime_s():
    with open("/proc/uptime") as f:
        return int(float(f.read().split()[0]))


def ping(addr):
    try:
        out = subprocess.run(["ping", "-c", "1", "-W", "1", addr], capture_output=True, text=True, timeout=4).stdout
    except Exception:
        return None
    m = re.search(r"time=([\d.]+) ms", out)
    return float(m.group(1)) if m else None


def tcp(addr, port):
    start = time.time()
    try:
        with socket.create_connection((addr, port), timeout=2):
            return round((time.time() - start) * 1000, 1)
    except Exception:
        return None


def probe(h):
    if h["probe"] == "icmp":
        return ping(h["addr"])
    return tcp(h["addr"], int(h["probe"].split(":")[1]))


def containers():
    try:
        out = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}|{{.State}}|{{.Status}}"],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    seen = {}
    for line in out.splitlines():
        name, state, status = (line.split("|") + ["", ""])[:3]
        seen[name] = (state, status)
    result = []
    for name, label in CONTAINERS:
        state, status = seen.get(name, ("missing", "not found"))
        result.append({"id": name, "name": label, "state": state, "status": status})
    return result


def secrets():
    try:
        with open(SECRETS) as f:
            return dict(l.rstrip("\r\n").split("=", 1) for l in f if "=" in l and not l.startswith("#"))
    except Exception:
        return {}


def api_get(url, token):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token.strip()})
    with urllib.request.urlopen(req, context=ssl._create_unverified_context(), timeout=15) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


RATINGS = ["Bad", "Fair", "Good", "Excellent"]


def wifi_rating(c):
    """Excellent/Good/Fair/Bad from signal (dBm) and SNR, one step down for heavy retries."""
    sig, snr = c.get("signal") or -100, c.get("snr") or 0
    if sig >= -55 and snr >= 40:
        r = 3
    elif sig >= -67 and snr >= 25:
        r = 2
    elif sig >= -75 and snr >= 15:
        r = 1
    else:
        r = 0
    poor = any((v or {}).get("severity") == "poor" for v in (c.get("health") or {}).values())
    if r and ((c.get("tx_retry_percentage") or 0) > 20 or poor):
        r -= 1
    return RATINGS[r]


def reservation_names(sec, state):
    """MAC -> description from the home Wi-Fi DHCP reservations (the names set on the FortiGate).
    Refreshed every 10 minutes to keep FortiGate API calls low."""
    cache = state.get("dhcp_names") or {}
    if time.time() - cache.get("ts", 0) < 600:
        return cache.get("names", {})
    names = {}
    try:
        for s in api_get(sec["FG_URL"].rstrip("/") + "/api/v2/cmdb/system.dhcp/server", sec["FG_API_KEY"]).get("results", []):
            for r in s.get("reserved-address", []):
                if r.get("description"):
                    names[r["mac"].lower()] = r["description"]
    except Exception:
        return cache.get("names", {})
    state["dhcp_names"] = {"ts": int(time.time()), "names": names}
    return names


def client_name(c, names=None):
    if names and (c.get("mac") or "").lower() in names:
        return names[c["mac"].lower()]
    h = c.get("hostname") or ""
    if h and not re.fullmatch(r"[0-9a-fA-F]{12}|[0-9a-f-]{36}|none(-\d+)?", h):
        return h
    maker = c.get("manufacturer") or c.get("os")
    return ("%s device" % maker) if maker else "Unknown device"


def wifi(sec, state):
    if not sec.get("FG_API_KEY"):
        return None
    names = reservation_names(sec, state)
    try:
        rows = api_get(sec["FG_URL"].rstrip("/") + "/api/v2/monitor/wifi/client", sec["FG_API_KEY"]).get("results", [])
    except Exception as e:
        return {"error": str(e)[:120]}
    rows.sort(key=lambda c: -((c.get("bandwidth_tx") or 0) + (c.get("bandwidth_rx") or 0)))
    counts = {k: 0 for k in RATINGS}
    out = []
    for c in rows:
        rating = wifi_rating(c)
        counts[rating] += 1
        if len(out) < WIFI_TOP:
            out.append({"name": client_name(c, names), "named": (c.get("mac") or "").lower() in names, "ip": c.get("ip"), "ap": c.get("wtp_name"), "ssid": c.get("ssid"),
                        "band": "5 GHz" if "5G" in (c.get("radio_type") or "") else "2.4 GHz",
                        "signal": c.get("signal"), "snr": c.get("snr"), "retry": c.get("tx_retry_percentage"),
                        "kbps": round(((c.get("bandwidth_tx") or 0) + (c.get("bandwidth_rx") or 0)) / 1000),
                        "rating": rating})
    return {"total": len(rows), "counts": counts, "top": out}


def nas(sec):
    if not sec.get("TRUENAS_API_KEY"):
        return None
    base, key = sec["TRUENAS_API_BASE"].rstrip("/"), sec["TRUENAS_API_KEY"]
    try:
        info = api_get(base + "/system/info", key)
        pools = api_get(base + "/pool", key)
        disks = api_get(base + "/disk", key)
        alerts = api_get(base + "/alert/list", key)
    except Exception as e:
        return {"error": str(e)[:120]}
    return {
        "version": info.get("version"), "uptime": int(info.get("uptime_seconds") or 0),
        "cores": info.get("cores"), "load": (info.get("loadavg") or [0])[0], "mem_total": info.get("physmem"),
        "pools": [{"name": p["name"], "status": p["status"], "healthy": p["healthy"],
                   "size": p.get("size"), "used": p.get("allocated"),
                   "pct": round(100 * p["allocated"] / p["size"], 1) if p.get("size") else None,
                   "scrub": (p.get("scan") or {}).get("state")} for p in pools],
        "disks": [{"name": d["name"], "model": d.get("model"), "size": d.get("size"), "type": d.get("type")} for d in disks],
        "alerts": [{"level": a["level"], "text": (a.get("formatted") or "")[:140]} for a in alerts if not a.get("dismissed")],
    }


def workstation():
    try:
        with open(WORKSTATION_REPORT) as f:
            r = json.load(f)
    except Exception:
        return None
    # Age from when the file arrived here, not the report's own clock (workstation's clock drifts).
    r["ts"] = int(os.path.getmtime(WORKSTATION_REPORT))
    r["age"] = int(time.time()) - r["ts"]
    return r


def push(lst, v, n=HISTORY):
    lst.append(v)
    del lst[:-n]


def add_event(state, text):
    ev = state.setdefault("events", [])
    ev.insert(0, {"ts": int(time.time()), "text": text})
    del ev[EVENTS:]


def sample(state, extra):
    prev = state.get("cpu_prev")
    idle, total = cpu_times()
    cpu = 0.0
    if prev and total > prev[1]:
        cpu = round(100 * (1 - (idle - prev[0]) / (total - prev[1])), 1)
    state["cpu_prev"] = [idle, total]

    hist = state.setdefault("hist", {})
    streak = state.setdefault("streak", {})
    push(hist.setdefault("cpu", []), cpu)
    mem, disk = mem_pct(), disk_pct()
    push(hist.setdefault("mem", []), mem)

    def streak_of(key, cond):
        streak[key] = streak.get(key, 0) + 1 if cond else 0
        return streak[key]

    wan = ping(INTERNET)
    push(hist.setdefault("wan", []), wan if wan is not None else 0)

    hosts = []
    for h in HOSTS:
        rtt = probe(h)
        up = rtt is not None
        down_n = streak_of("down:" + h["id"], not up)
        was_down = state.get("was_down", {}).get(h["id"], False)
        is_down = down_n >= DOWN_N
        if is_down != was_down:
            add_event(state, "%s %s" % (h["name"], "stopped responding" if is_down else "is back"))
            state.setdefault("was_down", {})[h["id"]] = is_down
        push(hist.setdefault("rtt:" + h["id"], []), rtt if rtt is not None else 0)
        hosts.append({**h, "up": up, "down": is_down, "rtt": rtt, "hist": hist["rtt:" + h["id"]]})

    conts = containers()
    attention = []

    def flag(level, key, title, detail):
        attention.append({"level": level, "id": key, "title": title, "detail": detail})

    for h in hosts:
        if h["down"]:
            flag("red" if h["critical"] else "amber", "down:" + h["id"],
                 "%s is not responding" % h["name"], "%s (%s) has not answered for about a minute." % (h["role"], h["addr"]))
    if wan is None and streak_of("wan_down", True) >= DOWN_N:
        flag("red", "wan", "Internet check is failing", "Pings to %s are not getting through." % INTERNET)
    elif wan is not None:
        streak["wan_down"] = 0
        if wan > RTT_WARN:
            flag("amber", "wan_slow", "Internet is slow", "Round trip to %s is %d ms." % (INTERNET, wan))

    c_cpu_warn = streak_of("cpu_warn", cpu >= CPU_WARN)
    c_cpu_crit = streak_of("cpu_crit", cpu >= CPU_CRIT)
    if c_cpu_crit >= CPU_CRIT_N:
        flag("red", "cpu", "app-server CPU is pinned", "Above %d%% for about %d minutes." % (CPU_CRIT, c_cpu_crit // 2))
    elif c_cpu_warn >= CPU_WARN_N:
        flag("amber", "cpu", "app-server CPU is high", "Above %d%% for about %d minutes." % (CPU_WARN, c_cpu_warn // 2))
    if streak_of("mem_warn", mem >= MEM_WARN) >= CPU_WARN_N:
        flag("amber", "mem", "app-server memory is tight", "%d%% used for several minutes." % mem)
    if disk >= DISK_CRIT:
        flag("red", "disk", "app-server disk is almost full", "%d%% used." % disk)
    elif disk >= DISK_WARN:
        flag("amber", "disk", "app-server disk is filling up", "%d%% used." % disk)

    if conts is None:
        flag("amber", "docker", "Can't read Docker", "The collector could not list containers.")
    else:
        for c in conts:
            if c["state"] != "running":
                flag("red", "ct:" + c["id"], "%s is not running" % c["name"], "Container state: %s." % c["state"])
            was = state.setdefault("ct_down", {}).get(c["id"], False)
            now = c["state"] != "running"
            if now != was:
                add_event(state, "%s %s" % (c["name"], "stopped" if now else "is running again"))
                state["ct_down"][c["id"]] = now

    fg = workstation()
    if fg:
        push(hist.setdefault("workstation_cpu", []), fg.get("cpu", 0))
        push(hist.setdefault("workstation_mem", []), fg.get("mem", 0))
        fg["cpu_hist"], fg["mem_hist"] = hist["workstation_cpu"], hist["workstation_mem"]
        if fg["age"] > WORKSTATION_STALE:
            flag("amber", "workstation_stale", "workstation stopped reporting",
                 "Its last report was %d minutes ago. The reporter task on workstation may have stopped." % (fg["age"] // 60))
        else:
            for d in fg.get("disks", []):
                pct = round(100 * (1 - d["free"] / d["size"]), 1) if d.get("size") else 0
                if pct >= DISK_CRIT:
                    flag("red", "workstation_disk:" + d["d"], "workstation %s is almost full" % d["d"], "%d%% used." % pct)
                elif pct >= DISK_WARN:
                    flag("amber", "workstation_disk:" + d["d"], "workstation %s is filling up" % d["d"], "%d%% used." % pct)

    nv = extra.get("nas")
    if nv and not nv.get("error"):
        for p in nv["pools"]:
            if not p["healthy"] or p["status"] != "ONLINE":
                flag("red", "pool:" + p["name"], "NAS pool %s is %s" % (p["name"], p["status"].lower()), "TrueNAS reports the pool as unhealthy.")
            elif p["pct"] is not None and p["pct"] >= POOL_CRIT:
                flag("red", "pool:" + p["name"], "NAS pool %s is almost full" % p["name"], "%d%% used." % p["pct"])
            elif p["pct"] is not None and p["pct"] >= POOL_WARN:
                flag("amber", "pool:" + p["name"], "NAS pool %s is filling up" % p["name"], "%d%% used." % p["pct"])

    order = {"red": 0, "amber": 1}
    attention.sort(key=lambda a: order[a["level"]])
    return {
        "generated": int(time.time()),
        "self": {
            "name": "app-server", "role": "Docker host", "addr": "192.0.2.10",
            "cpu": cpu, "mem": mem, "disk": disk, "uptime": uptime_s(),
            "load": os.getloadavg()[0], "cores": os.cpu_count(),
            "cpu_hist": hist["cpu"], "mem_hist": hist["mem"],
        },
        "wan": {"addr": INTERNET, "rtt": wan, "hist": hist["wan"]},
        "hosts": hosts,
        "containers": conts or [],
        "workstation": fg,
        "nas": nv,
        "wifi": extra.get("wifi"),
        "attention": attention,
        "events": state.get("events", []),
    }


def write(status):
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = os.path.join(OUT_DIR, ".status.json.tmp")
    with open(tmp, "w") as f:
        json.dump(status, f, separators=(",", ":"))
    os.replace(tmp, os.path.join(OUT_DIR, "status.json"))


def main():
    state = load_state()
    n = int(sys.argv[1]) if len(sys.argv) > 1 else SAMPLES
    sec = secrets()
    extra = {"wifi": wifi(sec, state), "nas": nas(sec)}   # once per run: the FortiGate rate-limits hard
    for i in range(n):
        status = sample(state, extra)
        write(status)
        save_state(state)
        if i < n - 1:
            time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
