# Status-First Dashboard

**One page that answers "does anything need me right now?" before showing any charts.**

![Earlier version of the dashboard: two amber items that need attention, then CPU, memory and disk cards](docs/screenshot.jpg)

*Screenshot from the first version. The current page keeps the same banner and attention list, then shows Machines, Storage and Backups sections.*

## The problem

Once a household or small office has a few always-on machines (a server, a NAS, a firewall, a desktop, a VM host, some apps in Docker), checking on them means opening five different admin pages. Most dashboards make it worse: forty graphs and no answer to the only question that matters, *is anything wrong?* Problems hide until something breaks, and a backup that quietly stopped running is only discovered on the day you need it.

## The solution

A calm dashboard with a clear order:

1. **A banner at the top:** green "All good", amber "2 things need you", or red. If the data itself is stale, it says so instead of showing old numbers as current.
2. **"Needs attention" list:** each problem in plain words, for example "office-vm is not responding" or "app-server disk is filling up", tagged Urgent or Soon.
3. **The detail underneath:**
   - **Machines:** one card per machine with CPU and memory sparklines where the machine reports them, or reachability only where it doesn't.
   - **Storage:** every drive on every machine in one list, with the fullest drive, the number over 80% and the total free space at the top.
   - **Backups:** when each thing was last backed up and whether that is recent enough.
   - **Services, Internet and Recent activity:** Docker containers, the internet round trip, and recent state changes.

It has a few small parts and no database or framework:

```mermaid
flowchart LR
    W[Desktop PC<br/>workstation-report.ps1] -- every minute, scp --> I[(inbox/)]
    R[VM host reporter<br/>not included] -- hive.json --> I
    I --> C
    C[collector.py<br/>cron, every minute] -->|ping / tcp probes| H[Other hosts]
    C -->|docker ps| D[Containers]
    C -->|read-only API| N[NAS]
    C -->|file ages| B[Backup folders]
    C -- applies urgency rules --> S[(status.json)]
    S --> P[index.html<br/>re-reads every 10 s]
```

- `collector/collector.py` runs from cron on the server. It samples the machine, probes the other hosts, checks containers, reads the reports in its inbox, checks backup ages, applies the urgency rules and writes one `status.json`. It uses only the Python standard library and never changes anything it checks.
- `web/index.html` is one static page that re-reads `status.json` every 10 seconds. It holds no keys and works in any browser, or as an iframe tab inside Home Assistant.
- `agent/workstation-report.ps1` (started by `agent/run-hidden.vbs`) is an optional Windows reporter for a desktop PC. It sends CPU, memory, disks and uptime by `scp`.

## What it changes

- Checking on everything is one glance, not five logins.
- Problems show up as a sentence, not a graph you have to interpret.
- A problem only counts once it lasts, for example CPU high for 3 minutes or a host missing two checks in a row, so a single blip doesn't raise an alarm.
- The internet only counts as down when **every** check target fails. One slow resolver no longer raises a false red alert. When it is down, the alert says whether the firewall, the ISP modem and DNS still answer.
- Reports from other machines are timed by when they arrived, not by the sender's clock, so a desktop with a drifting clock can't look fresh when it isn't.
- Backups get their own section. If an automatic backup that used to work stops, it shows up as an attention item. Backups that were never set up are listed as "Needs a look" without raising an alarm.

## See it in 1 minute (no setup)

```bash
python -m http.server 8000
```

Open <http://localhost:8000/web/?src=../sample-data/status.json&demo=1>. The `demo` flag treats the fictional sample data as fresh. Backup ages and event times still count from the fixed sample timestamps, so they will read as days old.

Run the tests (no network or Docker needed, because every probe is replaced with a stub):

```bash
python -m unittest discover -s tests
```

## Run it for real

1. Edit the top of `collector/collector.py`:
   - `HOSTS`: name, address, probe (`icmp` or `tcp:<port>`), and whether the host is critical.
   - `CONTAINERS`: the Docker names to watch.
   - `WAN_TARGETS` and `ISP_MODEM`: what the internet check pings.
   - The thresholds.
   - The backup folders: `HA_BACKUPS`, `N8N_BACKUPS` and their warn/bad ages.
2. Optional NAS (TrueNAS): put `TRUENAS_API_BASE` and `TRUENAS_API_KEY` in a `secrets.env` file at the path given by `STATUS_SECRETS`. Use a read-only key, keep the file readable only by the collector's user, and never commit it. Leave it out and the NAS shows only reachability.
3. Deploy with `scripts/deploy.sh`. It copies the collector and page to the server and installs a cron job that runs every minute with `flock`. Set `HOST`, `WWW` and `APP` at the top first.
4. Optional, Windows desktop: schedule `agent/run-hidden.vbs` to run every minute. It runs `workstation-report.ps1` without a console window. Change the `scp` destination at the bottom of the script to your server and inbox path.
5. Open the page, or add it to Home Assistant as a webpage dashboard (`/local/status-board/index.html`).

You can change the paths with these environment variables: `STATUS_OUT_DIR`, `STATUS_STATE`, `STATUS_SECRETS`, `STATUS_WORKSTATION_REPORT` and `STATUS_HIVE_REPORT`.

**Not included in this repo** (the collector treats each one as optional):

- **VM-host reporter:** produces `inbox/hive.json`. The expected shape is the `hive` section of `sample-data/status.json`, without `ts`, `age` and `hist`, which the collector adds. Without it, the vm-host and automation-vm cards show reachability only.
- **Wi-Fi feed:** files at `WIFI_FEED` / `LEASES_FEED`. Without them, `wifi` in `status.json` holds an error message. The page does not show Wi-Fi.
- **Direct firewall API:** reading the firewall's API directly (`FG_DIRECT`, `FG_URL`, `FG_API_KEY`) is off by default.
- **`watcher.py` hook:** if a `watcher.py` sits next to the collector, the collector calls it after each run. Its errors are logged and never break the dashboard.

## Urgency rules

| Level | Trigger |
|---|---|
| Urgent (red) | A critical host silent for two checks in a row (about a minute); every internet target failing on two checks in a row; server CPU above 90% for about 5 min; any watched disk above 90% (server, desktop, VM host, automation VM); an expected container not running; NAS pool unhealthy or above 90% |
| Soon (amber) | Any of those disks above 80%; server CPU above 75% for about 3 min; server memory above 90% for about 3 min; a non-critical host down; best internet round trip above 150 ms; desktop or VM-host report older than 3 min; VM host API unreachable; a VM not running; Docker unreadable; NAS pool above 80%; Home Assistant backup missing or older than 72 h |

## Safety rules

- Read-only. The collector only reads `/proc`, file ages, `docker ps`, ping and TCP connects, and read-only API calls. It never restarts, deletes or fixes anything.
- No keys in the page or in `status.json`. Credentials stay in the operator's `secrets.env` on the server and are never committed (it is in `.gitignore`).
- Use read-only API keys.
- Everything in this repo is fictional: names, addresses (documentation ranges 192.0.2.0/24, 198.51.100.0/24 and 203.0.113.0/24) and data.

## Folder layout

```
collector/collector.py        collector: probes, rules, writes status.json
web/index.html                the dashboard page (static, no build step)
agent/workstation-report.ps1  optional Windows desktop reporter
agent/run-hidden.vbs          starts the reporter without a console window
scripts/deploy.sh             copies files to the server and installs the cron job
sample-data/status.json       fictional status for the offline demo and tests
template.example.json         fill-in sheet for adapting it to another site
tests/                        unit tests (python -m unittest discover -s tests)
docs/screenshot.jpg           screenshot
```

## Build your own

Hand [BUILD-WITH-AI.md](BUILD-WITH-AI.md) and a filled-in copy of `template.example.json` to an AI coding assistant to build or adapt it, for example to watch a small office, a shop's tills and printers, or a few cloud servers.

## License

MIT. See [LICENSE](LICENSE).
