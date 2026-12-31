# District and BookMyShow Monitor

![District and BookMyShow Monitor terminal banner](docs/palazzo-header.svg)

**Read-only District and BookMyShow IMAX showtime and seat-reopening alerts from an unrooted Android phone.**

| [![Scrapling logo](docs/logos/scrapling.png)](https://github.com/D4Vinci/Scrapling) | [![Termux logo](docs/logos/termux.svg)](https://termux.dev/en/) | [![Python logo](docs/logos/python.png)](https://www.python.org/) | [![Telegram logo](docs/logos/telegram.svg)](https://telegram.org/) |
| :---: | :---: | :---: | :---: |
| **Scrapling** | **Termux** | **Python** | **Telegram** |

🎬 [How it works](#how-it-works) · 🛠️ [Setup](#set-up-on-your-android-device) · ▶️ [Run continuously](#run-continuously) · 🔄 [Updating](#updating) · 🧪 [Development](#development-and-testing) · 📂 [Project layout](#project-layout)

## How it works

District and BookMyShow Monitor runs on an unrooted Android phone using **Termux** and `proot-distro` (Ubuntu) — no root access, jailbreak, or unlocked bootloader required. **Scrapling** fetches IMAX showtimes and seat availability, and each platform maintains its own SQLite state so either can surface a new show or seat release independently.

| Platform | New showtimes | Reopened seats |
| --- | --- | --- |
| 🟢 **District** | Polls the venue's published dates and indexes upcoming IMAX sessions | Compares live seat maps across 4 workers and queues qualifying releases for a dedicated sender |
| 🔴 **BookMyShow** | Scans cinema listings and alerts on showtimes added since the baseline | Compares live seat maps against saved snapshots and delivers qualifying releases |

```mermaid
flowchart LR
    subgraph Phone["Android · Termux"]
        subgraph Ubuntu["Ubuntu PRoot · Python + Scrapling"]
            D[District listings & seats] --> DS[(District SQLite state)]
            B[BookMyShow listings & seats] --> BS[(BookMyShow SQLite state)]
        end
    end
    DS --> SD[Seat delivery worker] --> T[Telegram alerts]
    BS --> T
```

### Reliability & safety

- **Read-only monitoring**: Workers never select, hold, or book seats.
- **Noise prevention**: The first readable seat map sets a silent baseline, and `fixed_initial` tracking prevents re-alerting on seats that were already open.
- **Resilient state**: Failed reads preserve the last good snapshot, and SQLite outboxes retain unsent Telegram alerts across retries.
- **Network guards**: Process-isolated request deadlines and shared SQLite DNS/connectivity circuit breakers pause polling during outages and probe before resuming.

### Why an Android phone instead of a cloud VM?

BookMyShow’s WAF and bot protection routinely block requests from cloud datacenter IP ranges (GCP, AWS, Azure, etc.) and non-India IP addresses with HTTP `403` or challenge pages. Running the workers on an Android phone in India via Termux sends requests from a normal mobile or residential IP, avoiding datacenter IP blocks while keeping polling low-volume and read-only.

### Terminal preview

Example output from a healthy run (counts vary with the venue schedule):

```text
monitor  ›  termux / ubuntu
───────────────────────────────────────────────────────
DISTRICT     listings   5 dates       0 failures
DISTRICT     seats      20 maps       0 failures
BOOKMYSHOW   listings   21 IMAX shows
BOOKMYSHOW   seats      20 maps       0 failures
───────────────────────────────────────────────────────
```

## Set up on your Android device

### 1. Install Termux prerequisites

Install Git, `proot-distro`, and the Termux service manager, then install Ubuntu:

```sh
pkg install git proot-distro termux-services
proot-distro install ubuntu
```

### 2. Configure Telegram credentials

Clone this repository in Termux, create your private `.env` file, and enter Ubuntu with the repo mounted at `/app`:

```sh
umask 077
cp .env.example .env
# Edit .env and fill in TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
proot-distro login --bind "$PWD:/app" ubuntu
```

Use your own BotFather token and chat ID. For a group or channel, grant the bot permission to post; for a private chat, start the bot there first.

### 3. Install Python dependencies (inside Ubuntu)

Create a virtual environment on the Ubuntu filesystem and note the interpreter path:

```sh
apt-get update
apt-get install -y python3 python3-venv
python3 -m venv "$HOME/.venvs/palazzo"
. "$HOME/.venvs/palazzo/bin/activate"
cd /app
python -m pip install -r requirements.txt
command -v python
```

### 4. Verify with a dry run

Test BookMyShow discovery and seat parsing in memory without sending Telegram alerts or modifying live baselines:

```sh
python bms_palazzo_listings.py --dry-run
python bms_palazzo_seats.py --dry-run
```

## Run continuously

Exit Ubuntu back to Termux (staying in the repository directory), start the service daemon, set `PALAZZO_PYTHON` to the absolute Python path reported inside Ubuntu, and run the installer. Set `PALAZZO_DISTRO` as well if you installed Ubuntu under a custom `proot-distro` alias.

```sh
service-daemon start
export PALAZZO_PYTHON='/your/ubuntu/virtualenv/bin/python'
bash scripts/install_services.sh
```

| Service | Job | Log under `runtime/` |
| --- | --- | --- |
| `palazzo-district` | District showtime discovery | `district.log` |
| `palazzo-district-seats` | District seat-map comparisons | `district-seats.log` |
| `palazzo-seat-delivery` | Independent District seat alert sender | `seat-delivery.log` |
| `palazzo-bms-listings` | BookMyShow new showtimes | `bms-palazzo-listings.log` |
| `palazzo-bms-seats` | BookMyShow seat-map comparisons | `bms-palazzo-seats.log` |

Useful `termux-services` commands:

```sh
sv status "$PREFIX/var/service/<service-name>"
sv restart "$PREFIX/var/service/<service-name>"
sv down "$PREFIX/var/service/<service-name>"
sv-disable <service-name>
```

Keep `.env` and `runtime/` private. Android power management and provider rate limits can interrupt polling; workers preserve baselines automatically on failed reads.

## Updating

To deploy updates on your Android device from Termux:

```sh
git pull origin main
for svc in palazzo-district palazzo-district-seats palazzo-seat-delivery palazzo-bms-listings palazzo-bms-seats; do
    sv restart "$PREFIX/var/service/$svc"
done
```

## Development and testing

Formatting and lint rules are defined in [`pyproject.toml`](pyproject.toml). Offline unit tests cover seat parsing, snapshot diffing, row/threshold policies, alert formatting, circuit breakers, and daily cleanup:

```sh
ruff check .
ruff format --check .
pytest -v
```

## Project layout

| Files | Purpose |
| --- | --- |
| [`district_alerts.py`](district_alerts.py), [`district_seats.py`](district_seats.py) | District showtime discovery and parallel seat comparisons |
| [`bms_palazzo_listings.py`](bms_palazzo_listings.py), [`bms_palazzo_seats.py`](bms_palazzo_seats.py) | BookMyShow IMAX showtime and seat workers |
| [`scrape_palazzo.py`](scrape_palazzo.py), [`district_transport.py`](district_transport.py), [`network_guard.py`](network_guard.py) | BookMyShow parsing, process-isolated District transport, and DNS circuit breakers |
| [`seat_monitor.py`](seat_monitor.py), [`seat_policy.py`](seat_policy.py), [`seat_alert_format.py`](seat_alert_format.py) | Snapshot diffing, row/threshold policies, and compact seat-range HTML formatting |
| [`seat_delivery.py`](seat_delivery.py), [`telegram_alerts.py`](telegram_alerts.py), [`bms_district_bridge.py`](bms_district_bridge.py) | Alert queues, Telegram delivery, and optional cross-platform verification bridge |
| [`maintenance.py`](maintenance.py), [`scripts/install_services.sh`](scripts/install_services.sh) | Scoped 3-day cleanup and Termux `runit` service installer |
| [`pyproject.toml`](pyproject.toml), [`tests/test_core.py`](tests/test_core.py) | Ruff lint/format configuration and offline unit test suite |

[Logo credits](docs/logos/README.md)
