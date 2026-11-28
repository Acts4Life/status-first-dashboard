# Build this with an AI assistant

Paste this file, or the repo link, into ChatGPT, Codex or Claude (any capable coding assistant works) and say: "Build this for my setup, step by step." It also works as a checklist if you build by hand.

## 1. What you are building

A status page for a handful of always-on machines that answers "does anything need me?" first. A collector writes one JSON file every minute, and a static page reads it.

**Core rules:**
- Status first, detail second. The top of the page is one banner plus a plain-language list of problems.
- Read-only. The collector never changes anything it checks.
- No database, no framework, no build step. Use the Python standard library and one HTML file.

## 2. Inputs

Give the assistant:

1. **This repo**, especially `sample-data/status.json` (the data contract) and `collector/collector.py` (the reference rules).
2. **A filled-in copy of `template.example.json`**: your company and brand, the machines and services to watch, the containers that must run, schedules with a time zone, backup expectations, and the AI provider you are using.
3. **Answers to these questions:**
   - Which machines are critical, meaning a red alert when they are down?
   - Is there a NAS or VM host with a read-only API worth adding?
   - Where will the page be viewed (a browser, a Home Assistant tab, a wall tablet)?
   - Which server runs the collector, and where can it serve a static file?

Never paste real API keys, passwords or client data into the chat. The assistant only needs the variable names.

## 3. Build steps (each ends with something you can check)

1. **status.json shape.** Agree on it first, using `sample-data/status.json` as the contract. It has these keys:
   - `generated`, `self`, `wan`, `hosts`, `containers`
   - `workstation` and `hive` (reports from other machines)
   - `nas`, `storage`, `backups`, `wifi`
   - `attention` (level red/amber, id, title, detail) and `events`
2. **Page** (`web/index.html`):
   - Banner, attention list, Machines cards with inline SVG sparklines, Storage (summary plus per-machine drives), Backups, Services, Internet and Recent activity.
   - Light and dark themes through CSS variables.
   - Re-read the JSON every 10 seconds, and show "Data is out of date" when `generated` is older than 150 seconds.
   - Support `?src=` and `?demo` so the page runs on sample data.

   *Done when the demo URL renders with no console errors.*
3. **Collector basics** (`collector/collector.py`):
   - CPU from `/proc/stat` deltas, memory from `/proc/meminfo`, disk with `shutil.disk_usage`, and uptime.
   - Keep history and streak counters in a small `state.json` between runs.
   - Write `status.json` atomically: write a temp file, then `os.replace`.
4. **Probes:**
   - `ping -c 1` for ICMP hosts, a socket connect for `tcp:<port>` hosts, and `docker ps -a` for containers.
   - A host is "down" only after two missed checks in a row.
   - The internet is down only when every target in `WAN_TARGETS` fails. Then the detail text says whether the firewall, the modem and DNS still answer.
5. **Urgency rules:**
   - Use a `flag(level, id, title, detail)` helper.
   - Use sustained-threshold streaks for CPU and memory.
   - Sort red before amber.
   - Add an event to Recent activity whenever a host or container changes state.
6. **Reports from other machines:**
   - Each machine drops a JSON file in an inbox folder, for example by `scp`.
   - Judge its age by when the file arrived (its mtime), not the sender's clock.
   - Flag amber when it is older than 3 minutes, and mark its drives "old report" on the page.
7. **Storage and backups:**
   - One storage list across all machines.
   - One backup row per thing that should be backed up: when it was last backed up and whether that is ok, warn or bad. Base this on the newest file's age in a backup folder, or on a job count from an API.
   - Only a backup that used to run and stopped becomes an attention item.
8. **Optional API sources:**
   - Read-only calls (for example to a NAS), made once per run and cached.
   - Show failures as text instead of crashing.
   - Back off when a device rate-limits you.
9. **Deploy:** cron every minute with `flock` so runs never overlap; two samples 30 seconds apart per run.
10. **Tests:** cover the pure functions (ratings, naming, storage, backup levels). Run the rules through `sample()` with the probes stubbed out, and check that the sample data has every section.

    *Done when `python -m unittest discover -s tests` passes.*

## 4. Constraints

- Never put API keys in the page, in `status.json`, in the template or in the repo. The operator keeps them in a `secrets.env` on the server (path in `STATUS_SECRETS`), readable only by the collector's user, and it stays in `.gitignore`.
- Use read-only API tokens. The collector must not restart, delete or "fix" anything.
- Examples and sample data must be fictional. Use documentation IP ranges (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24) and example.com names.
- Prefer one clear sentence over a new chart.

## 5. Acceptance checks

- [ ] `python -m unittest discover -s tests` passes.
- [ ] The demo URL shows the banner, attention list, Machines, Storage and Backups with no console errors.
- [ ] Stopping one critical host turns the banner red within about a minute, and it returns to green after the host comes back.
- [ ] Opening the page with no `status.json` shows "No data yet". Stopping the collector for 3 minutes turns the banner to "Data is out of date" and the header to "Stale".
- [ ] `grep` for your real keys, hostnames and addresses finds nothing in the repo.

## 6. Use this for another company

1. Copy `template.example.json` to a new file, for example `my-site.json`. Keep it out of the repo if it holds anything real.
2. Replace the fictional company name, brand name and colors, services (machines, addresses, probes, critical flags), containers, and schedules (time zone, collector cadence, backup expectations).
3. Choose your AI provider and model in `ai`. This only records which assistant you use for the rebuild. The dashboard itself makes no AI calls, and changing the brand never changes the provider.
4. Give the filled-in file and this guide to the assistant and ask it to apply the values to the places listed below.
5. Run `python -m unittest discover -s tests`. Then update `sample-data/status.json` and the tests for your hosts, and run them again.

**What actually reads what.** `template.example.json` is a **documentation input only**. No code in this repo loads it, so copying or editing it configures nothing by itself. Its values have to be carried into the files the code does read:

| Template field | Where it takes effect (read by code) |
|---|---|
| `company.name`, `brand.name` | Documentation only. Put them in the `<title>` and `<h1>` of `web/index.html` by hand. |
| `brand.colors` | Documentation only. Put them in the CSS variables `--green`, `--amber`, `--red` and `--blue` at the top of `web/index.html`. |
| `services` | `HOSTS` in `collector/collector.py` (`addr`, `probe` as `icmp` or `tcp:<port>`, `critical`). The machine running the collector (`"probe": "self"` in the template) is the `self` section, not a `HOSTS` entry. Also update the Machines list in `renderMachines()` in `web/index.html`. |
| `containers` | `CONTAINERS` in `collector/collector.py`. |
| `schedules.collector` | The cron line in `scripts/deploy.sh`. |
| `schedules.desktop_report` | The Windows scheduled task that runs `agent/run-hidden.vbs`. |
| `schedules.backups` | The backup folder paths and `*_WARN` / `*_BAD` hours in `collector/collector.py`. |
| `schedules.time_zone` | Documentation only. The collector stores Unix timestamps, and the page shows times in the viewer's browser time zone. |
| `ai.provider`, `ai.model` | Documentation only. They record which assistant you used for the rebuild. |

These settings are actually read at runtime, from environment variables supplied by the operator: `STATUS_OUT_DIR`, `STATUS_STATE`, `STATUS_SECRETS`, `STATUS_WORKSTATION_REPORT` and `STATUS_HIVE_REPORT`. Plus the keys inside the `secrets.env` they point to (`TRUENAS_API_BASE`, `TRUENAS_API_KEY`).

## 7. Adapting ideas

- **Different things to watch** (printers, tills, a website, a cloud VM): add a host with a `tcp:<port>` probe, or add a new section to the JSON plus a render function in the page.
- **Alerts to your phone:** in the collector, when an item first turns red, post it to a push service. Keep that send-only.
- **Windows-only setup:** run the collector with Task Scheduler, and replace the `/proc` readers with the CIM calls used in `agent/workstation-report.ps1`.
