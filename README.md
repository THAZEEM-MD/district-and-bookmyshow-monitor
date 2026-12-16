# Palazzo IMAX Monitor

![Palazzo IMAX Monitor terminal banner](docs/palazzo-header.svg)

**District and BookMyShow alerts for PVR Palazzo, Chennai, from an Android phone.**

<p>
  <a href="https://github.com/D4Vinci/Scrapling"><img src="https://raw.githubusercontent.com/D4Vinci/Scrapling/main/docs/assets/logo.png" height="32" alt="Scrapling logo" /> <strong>Scrapling</strong></a>
  &nbsp;·&nbsp;
  <a href="https://termux.dev/en/"><img src="https://upload.wikimedia.org/wikipedia/commons/b/b5/Termux.svg" height="32" alt="Termux logo" /> <strong>Termux</strong></a>
  &nbsp;·&nbsp;
  <a href="https://www.python.org/"><img src="https://s3.dualstack.us-east-2.amazonaws.com/pythondotorg-assets/media/community/logos/python-logo-only.png" height="32" alt="Python logo" /> <strong>Python</strong></a>
  &nbsp;·&nbsp;
  <a href="https://telegram.org/"><img src="https://telegram.org/img/t_logo.svg" height="32" alt="Telegram logo" /> <strong>Telegram</strong></a>
</p>

🎬 [How it works](#how-it-works) · 🛠️ [Set up on Android](#set-up-on-your-android-device) · ▶️ [Run continuously](#run-continuously) · 📂 [Project layout](#project-layout)

## How it works

Palazzo IMAX Monitor runs on Android under Termux. Ubuntu PRoot hosts the Python workers, and Scrapling fetches showtimes and seat availability for PVR Palazzo at Nexus Vijaya Mall. Each platform has its own SQLite history, so either can surface a new show or a seat change independently.

| Platform | New showtimes | Reopened seats |
| --- | --- | --- |
| 🟢 **District** | Reads the venue’s published dates and reports newly discovered IMAX sessions | Compares seat maps for upcoming sessions and queues qualifying releases for a separate sender |
| 🔴 **BookMyShow** | Scans the Palazzo listing and reports showtimes added since the baseline | Compares live seat maps with saved snapshots and sends qualifying releases |

```mermaid
flowchart LR
    subgraph Phone["Android · Termux"]
        subgraph Ubuntu["Ubuntu PRoot · Python + Scrapling"]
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
palazzo  ›  termux / ubuntu
───────────────────────────────────────────────────────
DISTRICT     listings   5 dates       0 failures
DISTRICT     seats      20 maps       0 failures
BOOKMYSHOW   listings   21 IMAX shows
BOOKMYSHOW   seats      20 maps       0 failures
───────────────────────────────────────────────────────
```

## Set up on your Android device

Install Termux, then install Git, PRoot and the Termux service manager. The monitor runs inside an Ubuntu PRoot environment with Python 3.12 and Scrapling.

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

Return to Termux and stay in the checkout. Start the Termux service manager if it is not already running. Set `PALAZZO_PYTHON` to the absolute interpreter path reported **inside Ubuntu** above, then run the installer. For a different PRoot distro alias, set `PALAZZO_DISTRO` as well.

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

## Terminal styling

The terminal preview is inspired by [Fancy Git](https://github.com/diogocavilha/fancy-git), a shell prompt theme. The banner uses Space Grotesk for the title and JetBrains Mono for terminal labels, with system font fallbacks. No fonts or shell themes are required to run the monitor.
