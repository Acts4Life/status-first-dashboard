# Status-First Dashboard

**One page that answers "does anything need me right now?" before showing any charts.**

![Dashboard showing two amber items that need attention, then CPU, memory and disk cards](docs/screenshot.jpg)

## The problem

Once a household or small office has a few always-on machines (a server, a NAS, a firewall, a desktop, some apps in Docker), checking on them means opening five different admin pages. Most dashboards make it worse: forty graphs and no answer to the only question that matters, *is anything wrong?* Problems hide until something breaks.

## The solution

A calm dashboard with a clear order:

1. **A banner at the top:** green "All good", amber "2 things need you", or red. If the data itself is stale, it says so instead of showing old numbers as current.
2. **"Needs attention" list:** each problem in plain words, for example "office-vm is not responding" or "app-server disk is filling up", tagged Urgent or Soon.
3. **The detail underneath:** server CPU, memory and disk with sparklines; the desktop PC; NAS pools and alerts; Wi-Fi devices rated Excellent to Bad; host reachability; Docker containers; recent changes.

It has three small parts and no database or framework:

```mermaid
flowchart LR
    W[Desktop PC<br/>workstation-report.ps1] -- every minute, scp --> C
    C[collector.py<br/>cron, every minute] -->|ping / tcp probes| H[Other hosts]
    C -->|docker ps| D[Containers]
    C -->|read-only API| N[NAS and firewall]
    C -- applies urgency rules --> S[(status.json)]
    S --> P[index.html<br/>re-reads every 10 s]
```

- `collector/collector.py` runs from cron on the server. It samples the machine, probes the other hosts, checks containers, applies the urgency rules and writes one `status.json`. Python standard library only, read-only.
- `web/index.html` is one static page that re-reads `status.json` every 10 seconds. It holds no keys and works in any browser, or as an iframe tab inside Home Assistant.
- `agent/workstation-report.ps1` is an optional Windows reporter for a desktop PC.

## What it changes

- Checking on everything is one glance, not five logins.
- Problems show up as a sentence, not a graph you have to interpret.
- A problem only counts after it lasts, for example CPU high for 3 minutes or a host missing two checks in a row, so one blip doesn't raise an alarm.
- Firewall API calls are cached and limited to once per run, because some firewalls rate-limit hard.

## See it in 1 minute (no setup)

```bash
python -m http.server 8000
```

Open <http://localhost:8000/web/?src=../sample-data/status.json&demo=1>. The `demo` flag treats the fictional sample data as fresh.

Run the tests:

```bash
python -m unittest discover -s tests
```

## Run it for real

1. Edit the top of `collector/collector.py`: `HOSTS` (name, address, probe type, critical or not), `CONTAINERS` (Docker names to watch) and the thresholds.
2. Optional: create a `secrets.env` next to the collector with `FG_URL` / `FG_API_KEY` (FortiGate, for Wi-Fi clients) and `TRUENAS_API_BASE` / `TRUENAS_API_KEY` (NAS). Use read-only API keys. Leave them out and those sections show "No data".
3. Deploy with `scripts/deploy.sh`. It copies the collector and page to the server and installs a cron job that runs every minute with `flock`. Set `HOST`, `WWW` and `APP` at the top first.
4. Optional, Windows desktop: schedule `agent/run-hidden.vbs` every minute. It runs `workstation-report.ps1` without a console window.
5. Open the page, or add it to Home Assistant as a webpage dashboard (`/local/status-board/index.html`).

Settings are environment variables: `STATUS_OUT_DIR`, `STATUS_STATE`, `STATUS_SECRETS`, `STATUS_WORKSTATION_REPORT`.

## Urgency rules

| Level | Trigger |
|---|---|
| Urgent (red) | A critical host silent for about a minute; internet check failing; CPU above 90% for 5 min; disk above 90%; an expected container not running; NAS pool unhealthy or above 90% |
| Soon (amber) | Disk above 80%; CPU above 75% for 3 min; memory above 90% for 3 min; a non-critical host down; internet round trip above 150 ms; desktop report older than 3 min |

## Build your own

Hand [BUILD-WITH-AI.md](BUILD-WITH-AI.md) to an AI coding assistant to build or adapt it, for example to watch a small office, a shop's tills and printers, or a few cloud servers.

## License

MIT. All names, addresses and data in this repo are fictional (addresses use the documentation ranges 192.0.2.0/24, 198.51.100.0/24 and 203.0.113.0/24).
