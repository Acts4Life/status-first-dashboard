# Build this with an AI assistant

Paste this file, or the repo link, into Claude, ChatGPT or Codex and say: "Build this for my setup, step by step." It is also a checklist if you build by hand.

## 1. What you are building

A status page for a handful of always-on machines that answers "does anything need me?" first. A collector writes one JSON file every minute; a static page reads it.

**Core rules:**
- Status first, detail second. The top of the page is one banner plus a plain-language list of problems.
- Read-only. The collector never changes anything it checks.
- No database, no framework, no build step. Python standard library and one HTML file.

## 2. Ask the owner first

1. Which machines should be watched, their addresses, and which ones are critical?
2. Which Docker containers must always be running?
3. Is there a firewall or NAS with a read-only API worth adding?
4. Where will the page be viewed (a browser, a Home Assistant tab, a wall tablet)?

## 3. Build order (each step ends with something you can see)

1. **status.json shape.** Agree on it first, using `sample-data/status.json` as the contract: `generated`, `self`, `wan`, `hosts`, `containers`, `workstation`, `nas`, `wifi`, `attention` (level red/amber, title, detail) and `events`.
2. **Page** (`web/index.html`): banner, attention list, cards with inline SVG sparklines, light and dark themes through CSS variables. Re-read the JSON every 10 seconds. Show "Data is out of date" if `generated` is older than 150 seconds. Support `?src=` and `?demo` so it runs on sample data. *Done when the demo URL renders with no console errors.*
3. **Collector basics** (`collector/collector.py`): CPU from `/proc/stat` deltas, memory from `/proc/meminfo`, disk with `shutil.disk_usage`, uptime. Keep history and streak counters in a small `state.json` between runs. Write `status.json` atomically (write a temp file, then `os.replace`).
4. **Probes:** `ping -c 1` for ICMP hosts, a socket connect for `tcp:<port>` hosts, `docker ps -a` for containers. A host is "down" only after two missed checks in a row.
5. **Urgency rules:** a `flag(level, id, title, detail)` helper; sustained-threshold streaks for CPU and memory; sort red before amber. Add an event to the recent-activity list whenever something changes state.
6. **Optional sources:** read-only API calls to the NAS and firewall, made once per run and cached, with failures shown as text instead of crashing. A desktop reporter that sends its own JSON by `scp`; judge its age by the file's arrival time, not the desktop's clock.
7. **Deploy:** cron every minute with `flock` so runs never overlap; two samples 30 seconds apart per run.
8. **Tests:** pure functions (ratings, naming, rules) plus a check that the sample data has every section. *Done when `python -m unittest discover -s tests` passes.*

## 4. Adapting it

- **Different things to watch** (printers, a website, a cloud VM): add a host with a `tcp:<port>` probe, or a new section in the JSON plus a render function in the page.
- **Alerts to your phone:** in the collector, when an item first turns red, post it to a push service such as ntfy or Telegram. Keep that send-only.
- **Windows-only setup:** run the collector with Task Scheduler; replace the `/proc` readers with the CIM calls used in `agent/workstation-report.ps1`.

## 5. Rules to keep

- Never put API keys in the page or in `status.json`. Keep them in `secrets.env` on the server, readable only by the collector's user.
- Use read-only API tokens.
- Prefer one clear sentence over a new chart.
