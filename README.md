# District and BookMyShow Monitor

![District and BookMyShow Monitor terminal banner](docs/palazzo-header.svg)

**District and BookMyShow showtime and seat alerts from an Android phone.**

| [![Scrapling logo](docs/logos/scrapling.png)](https://github.com/D4Vinci/Scrapling) | [![Termux logo](docs/logos/termux.svg)](https://termux.dev/en/) | [![Python logo](docs/logos/python.png)](https://www.python.org/) | [![Telegram logo](docs/logos/telegram.svg)](https://telegram.org/) |
| :---: | :---: | :---: | :---: |
| **Scrapling** | **Termux** | **Python** | **Telegram** |

🎬 [How it works](#how-it-works) · 🛠️ [Set up on Android](#set-up-on-your-android-device) · ▶️ [Run continuously](#run-continuously) · 📂 [Project layout](#project-layout)

## How it works

District and BookMyShow Monitor runs on an unrooted Android phone using Termux. Termux’s `proot-distro` tool runs the Ubuntu environment for the Python workers without Android root access, a jailbreak, or an unlocked bootloader. Scrapling fetches IMAX showtimes and seat availability. Each platform has its own SQLite history, so either can surface a new show or a seat change independently.

| Platform | New showtimes | Reopened seats |
| --- | --- | --- |
| 🟢 **District** | Reads the venue’s published dates and reports newly discovered IMAX sessions | Compares seat maps for upcoming sessions and queues qualifying releases for a separate sender |
| 🔴 **BookMyShow** | Scans cinema listings and reports showtimes added since the baseline | Compares live seat maps with saved snapshots and sends qualifying releases |

```mermaid
flowchart LR
    subgraph Phone["Android · Termux"]
        subgraph Ubuntu["Ubuntu in Termux · Python + Scrapling"]
            D[District listings and seats] --> DS[(District SQLite state)]
            B[BookMyShow listings and seats] --> BS[(BookMyShow SQLite state)]
        end
    end
    DS --> T[Telegram alerts]
    BS --> T
```

The first readable seat map establishes a silent baseline. Failed reads preserve the last good snapshot. All workers perform read-only monitoring.

### Terminal preview

The following excerpt shows the shape of a healthy run. Counts vary with the venue schedule.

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

Install Termux, then install Git, `proot-distro`, and the Termux service manager. The Ubuntu environment provides Python 3.12 and runs entirely within Termux on standard Android.

```sh
pkg install git proot-distro termux-services
proot-distro install ubuntu
```

Clone this repository from GitHub in Termux. From the checkout, create your private configuration, then open Ubuntu with the checkout mounted at `/app`.

```sh
umask 077
cp .env.example .env
# Edit .env and fill in TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.
proot-distro login --bind "$PWD:/app" ubuntu
```

Use your own BotFather token and chat ID. For a group or channel, grant the bot permission to post. For a private chat, start the bot there first.

Inside Ubuntu, install dependencies in a virtual environment on the Ubuntu filesystem.

```sh
apt-get update
apt-get install -y python3 python3-venv
python3 -m venv "$HOME/.venvs/palazzo"
. "$HOME/.venvs/palazzo/bin/activate"
cd /app
python -m pip install -r requirements.txt
command -v python
```

Run a BookMyShow verification without sending alerts or changing the live baselines.

```sh
python bms_palazzo_listings.py --dry-run
python bms_palazzo_seats.py --dry-run
```

## Run continuously

Return to Termux and stay in the checkout. Start the Termux service manager if it is not already running. Set `PALAZZO_PYTHON` to the absolute interpreter path reported **inside Ubuntu** above, then run the installer. If you installed Ubuntu under a different `proot-distro` alias, set `PALAZZO_DISTRO` as well.

```sh
service-daemon start
export PALAZZO_PYTHON='/your/ubuntu/virtualenv/bin/python'
bash scripts/install_services.sh
```

| Service | Job | Log under `runtime/` |
| --- | --- | --- |
| `palazzo-district` | District new showtimes | `district.log` |
| `palazzo-district-seats` | District seat changes | `district-seats.log` |
| `palazzo-seat-delivery` | District seat alert delivery | `seat-delivery.log` |
| `palazzo-bms-listings` | BookMyShow new showtimes | `bms-palazzo-listings.log` |
| `palazzo-bms-seats` | BookMyShow seat changes | `bms-palazzo-seats.log` |

Use `sv status "$PREFIX/var/service/<service-name>"` to check a worker and `sv down "$PREFIX/var/service/<service-name>"` to stop it. Use `sv-disable <service-name>` to disable automatic startup. Keep `.env` and `runtime/` private. Android power management and provider access restrictions can interrupt polling. The workers preserve baselines on failed seat reads.

## Project layout

| Files | Purpose |
| --- | --- |
| [`district_alerts.py`](district_alerts.py), [`district_seats.py`](district_seats.py) | District showtime discovery and seat comparisons |
| [`bms_palazzo_listings.py`](bms_palazzo_listings.py), [`bms_palazzo_seats.py`](bms_palazzo_seats.py) | BookMyShow IMAX showtime and seat workers |
| [`scrape_palazzo.py`](scrape_palazzo.py), [`district_transport.py`](district_transport.py) | BookMyShow parsing and District request handling |
| [`seat_monitor.py`](seat_monitor.py), [`seat_policy.py`](seat_policy.py) | Snapshot comparison and seat alert rules |
| [`seat_delivery.py`](seat_delivery.py), [`telegram_alerts.py`](telegram_alerts.py) | Alert queues, formatting, and Telegram delivery |
| [`scripts/install_services.sh`](scripts/install_services.sh) | Installs the supervised Termux workers using the local checkout and the Python path you supply |

[Logo credits](docs/logos/README.md)
