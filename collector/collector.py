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
# 2026-11-27: Wi-Fi clients and DHCP leases now come from the Wi-Fi tab's collector (~/wifi-collector), which reads
# them through firewall-proxy. This collector's own FG_API_KEY is rejected by the FortiGate (401 since at least
# 2026-11-10), and retrying it every few minutes is failed-login noise on the firewall. Set FG_DIRECT = True
# only after FG_API_KEY in secrets.env is replaced with a working key; reservation names then refresh again.
FG_DIRECT = False
WIFI_FEED = "/opt/wifi-collector/clients-raw.json"
LEASES_FEED = "/opt/wifi-collector/leases-raw.json"
FEED_STALE = 180      # seconds before the Wi-Fi feed counts as not updating

# name, address, probe, critical. probe is "icmp" or "tcp:<port>".
HOSTS = [
    {"id": "gate", "name": "firewall", "role": "FortiGate", "addr": "192.0.2.1", "probe": "icmp", "critical": True},
    {"id": "workstation", "name": "workstation", "role": "Hyper-V host", "addr": "192.0.2.44", "probe": "icmp", "critical": True},
    {"id": "vault", "name": "nas", "role": "NAS", "addr": "198.51.100.10", "probe": "icmp", "critical": True},
    {"id": "office", "name": "office-vm", "role": "Business VM", "addr": "203.0.113.2", "probe": "tcp:22", "critical": False},
    {"id": "hive", "name": "vm-host", "role": "Proxmox host", "addr": "192.0.2.60", "probe": "icmp", "critical": True},
    {"id": "runner", "name": "automation-vm", "role": "Automation VM", "addr": "192.0.2.61", "probe": "icmp", "critical": True},
]
# 2026-11-27: vm-host and automation-vm report through automation-vm's reporter (agent/hive_report.py, systemd timer
# status-board-report) into inbox/hive.json, like workstation's workstation.json.
HIVE_REPORT = os.environ.get("STATUS_HIVE_REPORT", "/opt/status-board/inbox/hive.json")
HIVE_STALE = 180
# Backups shown on the Systems tab (2026-11-27). Ages in hours.
HA_BACKUPS = "/opt/homeassistant/backups"
N8N_BACKUPS = "/opt/n8n_backups"
HA_BACKUP_WARN, HA_BACKUP_BAD = 36, 72
N8N_BACKUP_WARN, N8N_BACKUP_BAD = 8 * 24, 30 * 24
LOCAL_FS = {"ext4", "ext3", "xfs", "btrfs", "zfs", "vfat"}
INTERNET = "1.1.1.1"   # label only; the live check uses WAN_TARGETS below
# Internet is only "down" when ALL of these fail (2026-11-19: Cloudflare alone was
# lossy/slow while the internet was fine, which caused a false RED alert).
WAN_TARGETS = ["1.1.1.1", "8.8.8.8", "203.0.113.53"]
ISP_MODEM = "192.0.2.254"   # hop 2 from the firewall, used only for the diagnosis text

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


def wan_check():
    """Ping every WAN target (one retry for any that miss). Returns (best_rtt, addr_of_best, failed_list)."""
    best, best_addr, failed = None, WAN_TARGETS[0], []
    for a in WAN_TARGETS:
        r = ping(a)
        if r is None:
            r = ping(a)
        if r is None:
            failed.append(a)
        elif best is None or r < best:
            best, best_addr = r, a
    return best, best_addr, failed


def wan_diagnosis(failed):
    gate = ping("192.0.2.1") is not None
    modem = ping(ISP_MODEM) is not None
    try:
        socket.getaddrinfo("example.com", 443)
        dns = True
    except Exception:
        dns = False
    return "Failed: %s. Firewall reachable: %s. ISP modem reachable: %s. DNS works: %s." % (
        ", ".join(failed), "yes" if gate else "NO", "yes" if modem else "NO", "yes" if dns else "NO")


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
LAST_ROWS = []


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
    if not FG_DIRECT or time.time() - cache.get("ts", 0) < 600 or state.get("fg_cool", 0) > time.time():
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


def read_feed(path, max_age):
    """Rows from a ~/wifi-collector feed file, or None when it is missing or older than max_age seconds."""
    try:
        with open(path) as f:
            d = json.load(f)
    except Exception:
        return None
    if time.time() - (d.get("ts") or 0) > max_age:
        return None
    return d.get("rows") or []


def wifi(sec, state):
    names = reservation_names(sec, state)
    if not FG_DIRECT:
        rows = read_feed(WIFI_FEED, FEED_STALE)
        if rows is None:
            return {"error": "Wi-Fi feed from the Wi-Fi tab is not updating"}
        rows = list(rows)
    else:
        if not sec.get("FG_API_KEY"):
            return None
        if state.get("fg_cool", 0) > time.time():
            return {"error": "FortiGate rate-limited; backing off"}
        try:
            rows = api_get(sec["FG_URL"].rstrip("/") + "/api/v2/monitor/wifi/client", sec["FG_API_KEY"]).get("results", [])
        except Exception as e:
            if "429" in str(e):
                state["fg_cool"] = time.time() + 300   # stop retrying for 5 minutes; hammering extends the lockout
            return {"error": str(e)[:120]}
    LAST_ROWS[:] = rows   # raw rows for watcher.py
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


def local_disks():
    """Local filesystems on app-server (network mounts are left out; the NAS reports its own pools)."""
    out, seen = [], set()
    try:
        with open("/proc/mounts") as f:
            for line in f:
                dev, mnt, fs = line.split()[:3]
                if fs not in LOCAL_FS or dev in seen:
                    continue
                seen.add(dev)
                u = shutil.disk_usage(mnt)
                if u.total >= 1e9:
                    out.append({"name": mnt, "used": u.used, "total": u.total})
    except Exception:
        pass
    return out


def hive_report():
    try:
        with open(HIVE_REPORT) as f:
            r = json.load(f)
    except Exception:
        return None
    r["ts"] = int(os.path.getmtime(HIVE_REPORT))   # arrival time, like workstation
    r["age"] = int(time.time()) - r["ts"]
    return r


def newest_file(path, suffixes):
    try:
        files = [os.path.join(path, f) for f in os.listdir(path) if f.endswith(suffixes)]
    except Exception:
        return None, 0, 0
    if not files:
        return None, 0, 0
    newest = max(files, key=os.path.getmtime)
    return int(os.path.getmtime(newest)), len(files), sum(os.path.getsize(f) for f in files)


def nas_jobs(sec, state):
    """Snapshot, replication and cloud-sync task counts on TrueNAS, refreshed every 15 minutes."""
    cache = state.get("nas_jobs") or {}
    if time.time() - cache.get("ts", 0) < 900:
        return cache.get("jobs")
    base, key = sec.get("TRUENAS_API_BASE", "").rstrip("/"), sec.get("TRUENAS_API_KEY")
    if not key:
        return None
    try:
        jobs = {k: len(api_get(base + p, key)) for k, p in
                (("snapshot", "/pool/snapshottask"), ("replication", "/replication"), ("cloudsync", "/cloudsync"))}
    except Exception:
        return cache.get("jobs")
    state["nas_jobs"] = {"ts": int(time.time()), "jobs": jobs}
    return jobs


def backups(hv, nasjobs):
    """One row per thing that should be backed up: when it last was, and whether that is recent enough."""
    now = time.time()
    rows = []

    def age_level(ts, warn_h, bad_h):
        if ts is None:
            return "bad"
        h = (now - ts) / 3600
        return "ok" if h < warn_h else "warn" if h < bad_h else "bad"

    ts, n, size = newest_file(HA_BACKUPS, (".tar",))
    rows.append({"id": "ha", "name": "Home Assistant", "last": ts, "level": age_level(ts, HA_BACKUP_WARN, HA_BACKUP_BAD),
                 "detail": ("Automatic daily backup. %d kept, %.1f GB. Stored on app-server only, so a disk failure there loses them too."
                            % (n, size / 1e9)) if ts else "No backup files found."})
    ts, n, size = newest_file(N8N_BACKUPS, (".tar.gz", ".tgz", ".json", ".zip"))
    rows.append({"id": "n8n", "name": "n8n workflows", "last": ts, "level": age_level(ts, N8N_BACKUP_WARN, N8N_BACKUP_BAD),
                 "detail": "Manual backup in ~/n8n_backups; nothing makes it automatically." if ts else "No backup files found."})
    if nasjobs is not None:
        snap = nasjobs.get("snapshot", 0)
        other = nasjobs.get("replication", 0) + nasjobs.get("cloudsync", 0)
        rows.append({"id": "nas", "name": "NAS data", "last": None,
                     "level": "ok" if snap else "warn",
                     "detail": ("%d snapshot schedule(s)" % snap if snap else "No snapshot schedule: a deleted or overwritten file cannot be rolled back.")
                     + (" %d copy job(s) to another place." % other if other else " No copy of the NAS exists anywhere else.")})
    h = (hv or {}).get("hive") or {}
    if h and not h.get("error"):
        jobs = [j for j in h.get("backup_jobs", []) if j.get("enabled")]
        lb = h.get("last_backup") or {}
        rows.append({"id": "pve", "name": "automation-vm VM", "last": lb.get("end"),
                     "level": ("ok" if lb.get("status") == "OK" and now - (lb.get("end") or 0) < 8 * 86400 else "warn") if jobs else "warn",
                     "detail": ("%d Proxmox backup job(s), last run %s." % (len(jobs), (lb.get("status") or "never").lower())) if jobs
                     else "No Proxmox backup job: the VM that runs Job-Hunt and the infra agent report has never been backed up."})
    return rows


def storage_list(local, fg, nv, hv):
    """Every disk on every machine, one list for the Storage section."""
    rows = []

    def add(machine, name, used, total, note=None, stale=False):
        if total:
            rows.append({"machine": machine, "name": name, "used": used, "total": total,
                         "pct": round(100 * used / total, 1), "note": note, "stale": stale})
    for d in local:
        add("app-server", d["name"], d["used"], d["total"])
    if fg:
        for d in fg.get("disks", []):
            add("workstation", "%s %s" % (d["d"], d.get("label") or ""), d["size"] - d["free"], d["size"], stale=fg["age"] > WORKSTATION_STALE)
    if nv and not nv.get("error"):
        for p in nv.get("pools", []):
            add("nas", p["name"], p.get("used") or 0, p.get("size"), note="pool")
    r = (hv or {}).get("runner") or {}
    for d in r.get("disks", []) if not r.get("error") else []:
        add("automation-vm", d["name"], d["used"], d["total"], stale=hv["age"] > HIVE_STALE)
    h = (hv or {}).get("hive") or {}
    labels = {"local": "system and backups (local)", "local-lvm": "VM disks (local-lvm)"}
    for s in h.get("storage", []) if not h.get("error") else []:
        add("vm-host", labels.get(s["name"], s["name"]), s.get("used") or 0, s.get("total"), stale=hv["age"] > HIVE_STALE)
    return rows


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

    wan, wan_addr, wan_failed = wan_check()
    if wan_failed and wan is not None:
        print("wan: partial failure, %s unreachable but internet is up via %s" % (", ".join(wan_failed), wan_addr))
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
        flag("red", "wan", "Internet is down", wan_diagnosis(wan_failed))
    elif wan is not None:
        streak["wan_down"] = 0
        if wan > RTT_WARN:
            flag("amber", "wan_slow", "Internet is slow", "Best round trip (via %s) is %d ms." % (wan_addr, wan))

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

    hv = hive_report()
    if hv:
        h, r = hv.get("hive") or {}, hv.get("runner") or {}
        for key, v in (("hive_cpu", h.get("cpu")), ("hive_mem", h.get("mem")), ("runner_cpu", r.get("cpu")), ("runner_mem", r.get("mem"))):
            push(hist.setdefault(key, []), v or 0)
        hv["hist"] = {k: hist[k] for k in ("hive_cpu", "hive_mem", "runner_cpu", "runner_mem")}
        if hv["age"] > HIVE_STALE:
            flag("amber", "hive_stale", "vm-host and automation-vm stopped reporting",
                 "The last report was %d minutes ago. Check the status-board-report timer on automation-vm." % (hv["age"] // 60))
        else:
            if h.get("error"):
                flag("amber", "hive_api", "Can't read vm-host", "automation-vm could not reach the Proxmox API (%s)." % h["error"])
            for g in h.get("guests", []):
                if g.get("status") != "running":
                    flag("amber", "guest:%s" % g["id"], "%s %s is %s" % (g["kind"], g.get("name") or g["id"], g.get("status")),
                         "On vm-host. Anything it runs is stopped too.")

    storage = storage_list(local_disks(), fg, nv, hv)
    for s in storage:
        if s["machine"] in ("vm-host", "automation-vm") and not s["stale"] and s["pct"] >= DISK_WARN:
            flag("red" if s["pct"] >= DISK_CRIT else "amber", "disk:%s:%s" % (s["machine"], s["name"]),
                 "%s %s is %s" % (s["machine"], s["name"], "almost full" if s["pct"] >= DISK_CRIT else "filling up"), "%d%% used." % s["pct"])

    bk = backups(hv, extra.get("nas_jobs"))
    for b in bk:
        if b["id"] == "ha" and b["level"] == "bad":   # only a backup that used to work and stopped is an alert
            flag("amber", "backup:ha", "Home Assistant has stopped backing up",
                 "Last backup %s." % (("%d days ago" % ((time.time() - b["last"]) // 86400)) if b["last"] else "not found"))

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
        "wan": {"addr": wan_addr, "rtt": wan, "hist": hist["wan"]},
        "hosts": hosts,
        "containers": conts or [],
        "workstation": fg,
        "nas": nv,
        "hive": hv,
        "storage": storage,
        "backups": bk,
        "wifi": extra.get("wifi"),   # no longer shown on the page (Wi-Fi tab); kept for anything reading status.json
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
    extra = {"wifi": wifi(sec, state), "nas": nas(sec), "nas_jobs": nas_jobs(sec, state)}   # once per run
    status = None
    for i in range(n):
        status = sample(state, extra)
        write(status)
        save_state(state)
        if i < n - 1:
            time.sleep(INTERVAL)
    try:   # network watcher (history, new devices, Telegram alerts); never allowed to break the dashboard
        import watcher
        wifi_ok = not (extra["wifi"] or {}).get("error")
        leases = []
        if wifi_ok and int(time.time() // 60) % 5 == 0 and not FG_DIRECT:
            leases = read_feed(LEASES_FEED, 600) or []
        elif wifi_ok and int(time.time() // 60) % 5 == 0:   # DHCP leases every 5 minutes only: the FortiGate throttles
            try:
                leases = api_get(sec["FG_URL"].rstrip("/") + "/api/v2/monitor/system/dhcp", sec["FG_API_KEY"]).get("results", [])
            except Exception as e:
                if "429" in str(e):
                    state["fg_cool"] = time.time() + 300
        watcher.run(sec, state, list(LAST_ROWS) if wifi_ok else None, status, leases, client_name, (state.get("dhcp_names") or {}).get("names", {}))
        save_state(state)
    except Exception as e:
        print("watcher error:", repr(e)[:200], file=sys.stderr)


if __name__ == "__main__":
    main()
