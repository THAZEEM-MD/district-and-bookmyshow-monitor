# Palazzo IMAX monitor for Termux

Monitor PVR Palazzo at Nexus Vijaya Mall, Chennai, for new IMAX showtimes and reopened seats on District and BookMyShow. Workers keep platform-specific SQLite baselines and send alerts to a Telegram chat you configure. The first readable seat map establishes a silent baseline. The workers read listings and seat availability without placing reservations or buying tickets.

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
