> **Note:** This branch includes AI-assisted code generation. Treat it with appropriate caution.

# ISIS Beam and MCR News Monitor

This is a Python application that monitors the status of the ISIS beam, experiment updates, and MCR news, sending notifications to designated Microsoft Teams channels. It provides a concurrent monitoring system for real-time facility updates.

## Features

- **Beam Updates**: Monitors the ISIS beam status and sends debounced state-change cards (with severity colour, emoji, current/previous readings and time-in-state) based on configurable thresholds. Correlated multi-target trips are called out in the same card.
- **Experiment Updates**: Tracks run starts/finishes on any number of instruments, each with its own notify threshold, using each instrument's total µA·h collected (`IN:<NAME>:DAE:TOTALUAMPS`): previous-run stats and the new run's target, collection rate and ETA, a warning if data collection stalls while that instrument's beam is on and its DAE is running (and a card when it resumes), and a summary of each experiment (runs, µA·h, duration) when the instrument's RB number changes or goes to "0" (no experiment).
- **MCR News**: Fetches the latest Main Control Room (MCR) news and classifies each update's severity (good/attention/warning) by keyword, with an optional "Open MCR news" link.
- **Daily Summary**: Sends a per-target uptime/trip/sparkline summary card once a day at a configurable time, with the runs and µA·h of each instrument on that target over the last 24h.
- **Microsoft Teams Integration**: Sends rich Adaptive Cards directly to configured Teams webhook URLs.
- **Signed Webhook (optional)**: Can also POST every notification as HMAC-signed JSON, e.g. to the optional ISIS Push Site for mobile push notifications (see [Signed webhook](#signed-webhook-push) below).
- **Dummy Notifier**: Includes a logging-based dummy notifier for testing and development without sending actual webhooks.
- **Concurrent Execution**: Uses `asyncio` to run beam and news monitors concurrently for real-time responsiveness.
- **Status**: With `[PUSH] url` set, the push site's Status page shows each beam with its last 24h, each instrument's run and progress towards its notify threshold (µA·h), the MCR news and the daemon's health. `isis-monitor status` prints the same on the host.
- **Outage Card**: If the push site stops taking the status for 5 minutes, a Teams card on the beam channel says that phones aren't getting notifications, and another says when they are again (see [Signed webhook](#signed-webhook-push)).
- **Config Editor**: `isis-monitor config` edits the instruments and notification settings of the running daemon, which validates, saves and restarts itself to apply them.

## Requirements

Ensure you have Python 3.12+ installed. In a virtual environment, install the
dependencies and then the monitor from the checkout, which also installs the
`isis-monitor` command:

```bash
pip install --require-hashes --only-binary :all: -r requirements.txt
pip install --no-deps --no-build-isolation -e .
```

The first step installs exactly the versions in `requirements.txt`, refusing a
download whose hash differs and never running a package's own build code. The second
adds the monitor itself without fetching anything: `--no-deps` as its dependencies are
already there, `--no-build-isolation` so that it's built with the setuptools from the
first step rather than a freshly downloaded one. The hashes, `--only-binary` and
`--no-deps` follow pip's
[Secure installs](https://pip.pypa.io/en/stable/topics/secure-installs/) page;
`--no-build-isolation` is on the
[pip install](https://pip.pypa.io/en/stable/cli/pip_install/) page. To see what it
avoids, run the second step without it and with `-v`: pip downloads setuptools.

Try both steps in a throwaway virtual environment first:

```bash
python3 -m venv .venv-try
.venv-try/bin/pip install --require-hashes --only-binary :all: -r requirements.txt
.venv-try/bin/pip install --no-deps --no-build-isolation -e .
.venv-try/bin/isis-monitor --version
rm -r .venv-try
```

### Development

For development and testing, `requirements-dev.txt` has the same versions plus the
development tools:

```bash
pip install --require-hashes --only-binary :all: -r requirements-dev.txt
pip install --no-deps --no-build-isolation -e .
```

Run the tests, optionally with a coverage report (branch coverage, listing uncovered lines):

```bash
pytest
pytest --cov=isis_monitor --cov-branch --cov-report=term-missing
```

`pyproject.toml` sets the range of versions allowed, and the two lock files pin one
version of each within it. After changing the ranges (or `requirements-build.in`, the
setuptools for the build), regenerate both with [uv](https://docs.astral.sh/uv/), in
this order, as the second takes its pins from the first:

```bash
uv pip compile --universal --python-version 3.12 --generate-hashes pyproject.toml requirements-build.in -o requirements.txt
uv pip compile --universal --python-version 3.12 --generate-hashes --extra dev -c requirements.txt pyproject.toml requirements-build.in -o requirements-dev.txt
```

Add `--upgrade` to both to move to the latest versions; without it they keep the pins
they have.

## Configuration

The application reads an INI file. `config.ini.example` is the annotated example,
with every setting below; start from a copy of it:

1. `cp config.ini.example config.ini`
2. Add your Teams webhook URLs in `[WEBHOOKS]`.
3. Add an `[INSTRUMENT:<NAME>]` section for each instrument to monitor (see [Instruments](#instruments)).

The whole file is checked when any command starts, and an invalid value stops it with
a `Configuration error` naming the setting. A blank number (e.g. `retention_days =`)
means the default, and unknown sections and keys are logged as a warning. Relative
paths are relative to the config file's directory.

### Configuration reference

Only `[DATA] mcr_news_url` and at least one `[INSTRUMENT:<NAME>]` section with a
`notify_counts` are required; everything else, including whole sections, may be left out.
Times are in seconds unless the key says minutes.

| Section | Key | Default | Allowed values | Meaning |
|---|---|---|---|---|
| `[DATA]` | `mcr_news_url` | none (**required**) | URL | The MCR news text feed. |
| | `isis_websocket_url` | blank | PVWS WebSocket URL | The PV feed for beams and instruments; blank (logged as a warning) watches neither. |
| | `mcr_page_url` | blank | URL | Link for an "Open MCR news" button on MCR cards; blank for none. |
| `[WEBHOOKS]` | `beam_teams_url` | blank | `https://` URL | Teams webhook for beam cards, the daily summary and the push site's outage cards; blank disables it. |
| | `experiment_teams_url` | blank | `https://` URL | Teams webhook for every instrument's run and experiment cards; blank disables it. |
| | `news_teams_url` | blank | `https://` URL | Teams webhook for MCR news cards; blank disables it. |
| `[PUSH]` | `url` | blank | `http://` or `https://` URL, or `unix:` and a socket's absolute path | Also POST every notification, signed, here, and the status to this URL plus `/status`; blank disables it. `unix:/run/isis-push-site/ingest.sock` posts to `/ingest` over the push site's socket. Plain `http://` to a non-local host is warned about. |
| | `secret_file` | blank | file of 32 to 4096 characters | The shared signing secret; only the daemon reads it, and a world-readable file is warned about. Unset, the daemon reads systemd's `push-secret` credential (`LoadCredential=` in its unit), which it then needs. |
| | `timeout` | 2 | 0.5 to 30 | Seconds before each push attempt is abandoned. |
| `[PVS]` | `instrument_target` | `TS1` | `TS1`, `TS2`, `Muons` (any case; `Muon` too) | The `beam_target` of instruments that don't set one and that `CS:INSTLIST` doesn't put on TS1, TS2 or MUON. |
| `[TIMEOUTS_INTERVALS]` | `mcr_poll_interval` | 60 | 5 to 86400 | Seconds between MCR news polls. |
| | `beam_reconnect_interval` | 5 | 0.5 to 3600 | Seconds before retrying a lost PVWS connection. |
| | `webhook_timeout` | 10 | 1 to 300 | Seconds before a Teams send is abandoned. |
| `[DAEMON]` | `db_path` | `beam_monitor.db` | path | SQLite database of history and state. |
| | `socket_path` | `isis_beam_monitor.sock` | path of at most 107 bytes once made absolute | Unix socket the other commands use to reach the daemon. Keep it out of shared directories such as `/tmp`. |
| | `lock_file` | `isis_beam_monitor.lock` | path | Lock that keeps to one daemon per config. |
| | `sample_interval` | 60 | 10 to 3600 | Seconds between beam history samples, which is also how often state is saved. |
| | `status_interval` | 5 | 1 to 3600 | Seconds between checks for a changed status to send to `[PUSH] url`; an unchanged one is sent every 30s. |
| | `retention_days` | 7 | whole number, 1 to 365 | Days of beam history kept in the database. |
| `[LOGGING]` | `level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` (any case) | The daemon's log level. It always logs to stderr (journald under systemd). |
| | `file` | blank | path | Also log to this rotating file (5 MB × 3); blank for none. |
| `[NOTIFICATIONS]` | `timezone` | `Europe/London` | IANA timezone | For card timestamps and `summary_time`. |
| | `debounce_seconds` | 20 | 0 to 3600 | How long a beam state change must last before its card is sent, filtering out flickers. |
| | `stall_minutes` | 15 | above 0, at most 10080 (7 days) | How long the µA·h collected can stay flat, while the instrument's beam is on and its DAE running, before a stall warning. |
| | `finish_warning_minutes` | 15 | 0 to 10080 | How long before a run is expected to reach its `notify_counts` the "run about to finish" card is sent (0 = once it's reached). |
| | `summary_time` | `08:00` | `HH:MM`, 00:00 to 23:59 | When the daily beam-uptime summary is sent, in `timezone`. |
| `[INSTRUMENT:<NAME>]` | `notify_counts` | none (**required**) | positive number, or `auto, <positive number>` | The run's target in total µA·h collected; `auto` sets it per run (see [Instruments](#instruments)). |
| | `beam_target` | from `CS:INSTLIST` | `TS1`, `TS2`, `Muons` (any case; `Muon` too) | The beam reported on run cards and checked before stall warnings. Unset, it's the instrument's target station from `CS:INSTLIST`, else `[PVS] instrument_target`. |
| | `channel` | `experiment` | `experiment`, `instrument` (any case) | The Teams payload `channel` of its cards: "Experiment Updates", or the instrument's name. |
| `[BEAM:<NAME>]` | `pv` | `AC:TS1:BEAM:CURR`, `AC:TS2:BEAM:CURR`, `AC:MUON:BEAM:CURR` | PV name, different for each beam | The beam's current, in µA. |
| | `boundaries` | TS1 `0, 50, 140`; TS2 `0, 10, 30`; Muons `0, 2, 5` | 3 finite numbers, in increasing order (equal allowed) | Power cutoffs in µA: off at or below the first, low below the second, medium below the third, else high. |

`<NAME>` in `[INSTRUMENT:<NAME>]` may contain letters, digits, `_` and `-` and is
upper-cased; each instrument appears once. `[BEAM:<NAME>]` is `TS1`, `TS2` or `Muons`
(any case; `Muon` too), once each.

### Instruments

Run notifications for every instrument go to `experiment_teams_url`, with the
instrument name in the card title (e.g. "PEARL: New run started").

The PVs are derived from the name: progress (total µA·h collected this run) from
`IN:<NAME>:DAE:TOTALUAMPS`, the run name from `IN:<NAME>:DAE:WDTITLE`, the run state
from `IN:<NAME>:DAE:RUNSTATE_STR`, the run number from `IN:<NAME>:DAE:RUNNUMBER`, its
start time from `IN:<NAME>:DAE:STARTTIME` and the experiment's RB number from
`IN:<NAME>:DAE:_RBNUMBER`.

Runs are told apart by their run number, which the DAE moves on (+1) as a run ends. A
run starts once it's been under way (past BEGINNING) for 1s under a new number, and
completes when its number moves on, with the µA·h it had then. Retitling a run, or
setting the next run's title before it begins, sends nothing. An abort keeps the
number: the run is begun again under it (seen by its `DAE:STARTTIME`), which isn't
another run; if its title changed since it began (e.g. a new temperature), a "Run …
restarted" card says so. After a reconnect, a restart or an outage, PVWS re-sends every
PV in no fixed order, so nothing is decided until both the run number and state have
come, and a run begun meanwhile waits up to 10s for its title; a run begun and ended
unseen meanwhile is still recorded, with its final total if the DAE's counts still
show it.
A daemon started mid-run picks the run up without a card. Stalls are only checked while
a run is under way and the DAE is RUNNING or VETOING, so a paused run, a run-control
wait or a run ended short of its target isn't reported as one.
Downstream flows that route on the payload's `channel` see "Experiment Updates" unless
an instrument sets `channel = instrument`.

The daemon also reads each instrument's PV prefix from `CS:INSTLIST`, as it isn't
always `IN:<NAME>:` (e.g. `PEARL_SETUP` is `IN:PEARL_5B:`). It caches the list, so a
restart starts with the right PVs; an instrument the list doesn't name (probably a
typo) is logged and keeps `IN:<NAME>:`.

With `notify_counts = auto, <number>`, each run's target is set when it starts, from the
median of the last 5 completed runs of the same experiment. Very short runs (under 1 µA·h
or a quarter of the typical run, e.g. a mistaken setup) are left out, and `<number>` is
used until 3 runs remain. The experiment is told apart by its RB number
(`IN:<NAME>:DAE:_RBNUMBER`): when it changes, including to "0" (no experiment), the
history starts again. The finishing
card shows an auto target as e.g. "60.5 / 60 µA·h (auto)", and `status` as "≈60".

### Signed webhook (`[PUSH]`)

Sends every notification, on all three channels, as HMAC-signed JSON to one URL as
well as to Teams. It's meant for the optional companion
[ISIS Push Site](https://github.com/MaxPelly/ISIS_Push_Site) (mobile push notifications,
v2.0.0 or later), but any receiver that checks the signature will work. It also sends
the daemon's status (beams, instruments, MCR news, health), signed the same way, to the
URL plus `/status` (e.g. `/ingest/status`), for the push site's Status page: within
`[DAEMON] status_interval` (5s) of any change, and at least every 30s.

The push site is installed on its own; its README covers setting it up, sharing the
secret with the monitor, and inviting people's phones. With its standard layout, set
`url = unix:/run/isis-push-site/ingest.sock` and leave `secret_file` unset: the unit
in `deploy/isis-beam-monitor.service` gives the daemon the site's secret as its
`push-secret` credential and puts it in the `isis-ingest` group, which can reach the
socket. Another receiver needs a secret file of its own, created owner-only, e.g.
`(umask 077; openssl rand -hex 32 > push.secret)`.

Each request has an `X-Timestamp` header (Unix seconds) and an `X-Signature` header:
the hex HMAC-SHA256 of `<timestamp>.<body>` under the secret (the file's contents with
surrounding whitespace, such as the trailing newline, removed). The body is a JSON
object (`"v": 1`) holding the notification's `id`, `title`, `text`,
`severity`, `urgency`, `emoji`, `facts`, `url`, `url_label`, `timestamp`
(ISO 8601, UTC), `topic` (`TS1`/`TS2`/`Muons`, the instrument name, `MCR`
or `Summary`) and `monitor_version`. `urgency` is `high`, to wake a sleeping phone at
once, for warnings and attention (e.g. a beam going off), a beam coming back on and all
MCR news, and `normal` for the rest. Push sites before 2.1.0 ignore it and work out the same.

If the receiver can't be reached, or answers 429 or 5xx, the notification is retried
for about 2 minutes, so a push site restart shorter than that doesn't lose it. A
longer `Retry-After` in the answer (up to 60s) is waited for. A retry keeps the same
`id` and is signed afresh. Later notifications queue behind it (100 at most), and one
that has waited over 10 minutes is dropped with a warning in the log, rather than
reaching phones as if new.

If the site has taken no status for 5 minutes, a "Push site down" card on the beam channel's
Teams webhook says why (it can't be reached, isn't answering, is failing or refuses the
monitor) and since when. The 5 minutes count from the first failure. A success or two in
between doesn't restart them, but the card waits until a minute after the last. "Push site
back" follows once the site has taken every status for a minute. With a long
`status_interval`, either comes with the first status sent after that. Restarting the daemon
neither repeats the card nor loses the all-clear, but starts the 5 minutes of an outage not
yet announced again. If Teams can't take the "down" card after the usual retries, it isn't
sent again, but "Push site back" still says since when. Without `beam_teams_url` there are no
cards, only the log's warnings. Both cards' `channel` is "Beam Updates", while every other
card on that webhook has its beam target's name, so a flow that routes on `channel` needs a
case for it.

## Status page

The live display is the push site's Status page: each beam with its last 24h, each
instrument's run and progress, the MCR news and the daemon's health, from the status
the daemon pushes to `[PUSH] url` plus `/status`. See the push site's README for
setting it up. Without the push site, `isis-monitor status` shows the same on the host.

## Usage

```bash
isis-monitor daemon path/to/config.ini [-n] [-d]   # run the monitor
isis-monitor status path/to/config.ini [--json]    # print its status, or its JSON
isis-monitor config path/to/config.ini             # edit instruments and notification settings
isis-monitor reconnect path/to/config.ini          # reconnect to PVWS and re-read the MCR news
isis-monitor stop path/to/config.ini               # shut it down cleanly
isis-monitor --version
```

The daemon runs the monitors, sends the notifications and keeps the history; the other
commands talk to it over its `[DAEMON] socket_path`, so they must run as the daemon's
user with the same config file. For the [service](#running-as-a-service-systemd), the
installed `isis-monitor` command sees to both: run `isis-monitor status`, `config`,
`reconnect` or `stop` without a path.

### Editing the configuration

Run `isis-monitor config path/to/config.ini` (for the service, `isis-monitor config`) to open a numbered menu of the notification settings
(`timezone`, `debounce_seconds`, `stall_minutes`,
`finish_warning_minutes`, `summary_time`) and the
instruments (name, notify threshold, beam target, Teams channel). Type a number to edit
that entry (Enter keeps the current value), `a` to add an instrument, `d <number>` to
delete one, `s` to review the changes and save, or `q` to leave without saving.

On save the daemon validates the new settings (nothing is written if they're invalid, and
you return to the menu to fix them), writes `config.ini`, and restarts itself in place (same
PID, so it works under systemd or when run by hand).
Things to know:

- The file is rewritten by Python's `configparser`, so **comments are lost**. The previous
  version is kept as `config.ini.bak`, and `config.ini.example` documents every setting.
- If the file changed since the editor opened it (a hand edit, or another editor saving
  first), the save is refused rather than overwriting those changes; reopen the editor.
- Saving drops unknown keys from instrument sections and writes an explicit `channel`
  for every instrument. `beam_target` is only written when it's set; choose `auto` to
  leave it to `CS:INSTLIST`.
- The daemon's user needs write access to `config.ini` and its directory (for the temporary
  file and `config.ini.bak`), as the service's has; otherwise saving fails with a write error.
- Each restart re-sends the beam "Monitor online" cards, as any daemon start does.
  `-n/--notify_current` is not re-applied on these restarts.
- Other settings (webhooks, paths, boundaries, …) are still edited by hand; restart the
  daemon afterwards (`sudoedit /etc/isis-beam-monitor/config.ini` and
  `sudo systemctl restart isis-beam-monitor` for the service, or
  `isis-monitor stop path/to/config.ini` and start it again). A later save from the editor
  also applies them, since it re-reads the file first.

### Daemon options

- `-n`, `--notify_current`: Send a notification for the current news immediately on a first start, when there's no saved news yet. Use `--no-notify_current` to disable (default behaviour: wait for new news before notifying). Otherwise the daemon compares against the news it last saw, so news posted while it was stopped is still announced.
- `-d`, `--dummy`, `--no-dummy`: Use a dummy notifier for testing purposes that logs to the console instead of sending actual webhooks.

For example, to try a configuration without sending anything:

```bash
isis-monitor daemon config.ini --dummy
```

### Running as a service (systemd)

The daemon runs as its own user, `isis-monitor`, in a systemd sandbox that can't see
`/home`, so a compromise can't reach your files. Its code is a root-owned checkout in
`/opt/isis-beam-monitor`, which it can't change. Its config is in
`/etc/isis-beam-monitor` (its own, so `isis-monitor config` can rewrite it), its
database in `/var/lib/isis-beam-monitor`, its socket and lock in
`/run/isis-beam-monitor` and its log file, if any, in `/var/log/isis-beam-monitor`;
systemd creates the last three. It restarts after a crash with backoff, but stays
stopped after `isis-monitor stop`, until `sudo systemctl start isis-beam-monitor`.

If it runs under your own user now, from before 2.2.0, see
[Moving from an install under your own user](#moving-from-an-install-under-your-own-user).
The commands here work in bash and fish. Run them as an account that can use `sudo`,
and `sudo -v` on its own first, so that no later line is taken for your password.

1. **Install the code** (a release tag, as root, so the daemon can't change it):
   ```bash
   sudo apt install python3-venv   # on Debian/Ubuntu, if venv isn't available yet
   sudo git clone --branch vX.Y.Z https://github.com/MaxPelly/ISIS_Beam_Monitor /opt/isis-beam-monitor
   sudo python3 -m venv /opt/isis-beam-monitor/.venv
   sudo /opt/isis-beam-monitor/.venv/bin/pip install --require-hashes --only-binary :all: -r /opt/isis-beam-monitor/requirements.txt
   sudo /opt/isis-beam-monitor/.venv/bin/pip install --no-deps --no-build-isolation -e /opt/isis-beam-monitor
   sudo chmod -R o+rX /opt/isis-beam-monitor   # in case your umask reaches sudo: isis-monitor must read it
   sudo useradd --system --no-create-home --shell /usr/sbin/nologin isis-monitor
   ```
   `pip` runs as root here, which is why it takes the two steps that
   [Requirements](#requirements) explains and gives a trial of. The rest is from
   git-clone(1), chmod(1) and useradd(8). Check that the daemon's user can run it, and
   which Python it uses:
   ```bash
   id isis-monitor
   sudo -u isis-monitor /opt/isis-beam-monitor/.venv/bin/isis-monitor --version
   readlink -f /opt/isis-beam-monitor/.venv/bin/python
   ```
   The last mustn't be under `/home` or `/root`, which the unit hides (`ProtectHome=`,
   systemd.exec(5)). If it is, make the venv again with the system's Python,
   `sudo /usr/bin/python3 -m venv --clear /opt/isis-beam-monitor/.venv`, and repeat both
   `pip` steps and the `chmod`.

2. **Install the config**, the daemon's alone as it holds the webhook URLs (install(1)):
   ```bash
   sudo install -d -m 700 -o isis-monitor -g isis-monitor /etc/isis-beam-monitor
   sudo install -m 600 -o isis-monitor -g isis-monitor /opt/isis-beam-monitor/config.ini.example /etc/isis-beam-monitor/config.ini
   sudoedit /etc/isis-beam-monitor/config.ini
   ```
   Fill it in, putting the daemon's files where the unit lets it write:
   ```ini
   [DAEMON]
   db_path = /var/lib/isis-beam-monitor/beam_monitor.db
   socket_path = /run/isis-beam-monitor/isis_beam_monitor.sock
   lock_file = /run/isis-beam-monitor/isis_beam_monitor.lock

   [LOGGING]
   # Optional: journald has the log too
   file = /var/log/isis-beam-monitor/monitor.log
   ```

3. **Install the unit and the `isis-monitor` command**, both root's:
   ```bash
   sudo install -m 644 /opt/isis-beam-monitor/deploy/isis-beam-monitor.service /etc/systemd/system/
   sudo install -m 755 /opt/isis-beam-monitor/deploy/isis-monitor /usr/local/bin/isis-monitor
   ```
   Without the push site, leave `[PUSH] url` unset and delete the unit's lines for it:
   ```bash
   sudo sed -i -e '/^LoadCredential=/d' -e '/^SupplementaryGroups=/d' /etc/systemd/system/isis-beam-monitor.service
   ```
   Then start it (systemctl(1)):
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now isis-beam-monitor
   systemctl status isis-beam-monitor
   isis-monitor status
   ```

`deploy/isis-monitor` runs `status`, `reconnect`, `config` and `stop` with that config,
from any directory, switching to `isis-monitor` with `sudo`: the daemon answers only its
own user. `isis-monitor --version` needs no `sudo`. The rest work only while the daemon runs, as systemd creates
`/run/isis-beam-monitor`. In a shell where a venv with the monitor is active,
`isis-monitor` is that venv's command instead.

**To upgrade,** check out the new tag, always run both `pip install` steps again (the
second alone succeeds even if the dependencies are out of date, which `pip check`
reports), and install the unit and the command again:

```bash
sudo git -C /opt/isis-beam-monitor fetch --tags
sudo git -C /opt/isis-beam-monitor checkout vX.Y.Z
sudo /opt/isis-beam-monitor/.venv/bin/pip install --require-hashes --only-binary :all: -r /opt/isis-beam-monitor/requirements.txt
sudo /opt/isis-beam-monitor/.venv/bin/pip install --no-deps --no-build-isolation -e /opt/isis-beam-monitor
sudo /opt/isis-beam-monitor/.venv/bin/pip check
sudo chmod -R o+rX /opt/isis-beam-monitor
sudo install -m 644 /opt/isis-beam-monitor/deploy/isis-beam-monitor.service /etc/systemd/system/
sudo install -m 755 /opt/isis-beam-monitor/deploy/isis-monitor /usr/local/bin/isis-monitor
```

Without the push site, delete the unit's two lines again, as in step 3. Then:

```bash
sudo systemctl daemon-reload
sudo systemctl restart isis-beam-monitor
```

To follow the unreleased branch instead, clone with `--branch AI_assisted_main`, or switch
an existing install to it. Then, at each upgrade, after the `fetch`, run this in place of
the `checkout` above:

```bash
sudo git -C /opt/isis-beam-monitor checkout --detach origin/AI_assisted_main
```

A plain `checkout AI_assisted_main` stays on the commit the local branch was at
(git-checkout(1)). `sudo git -C /opt/isis-beam-monitor log -1 --oneline` shows what's installed.

#### Moving from an install under your own user

Before 2.2.0 the daemon ran as your own user, from a checkout in your home directory.
Run these from that account. Everything new is built before the daemon is stopped, as
the push site (2.2.0 or later) tells phones "Monitor offline" once it has heard nothing
for 5 minutes: read steps 3 and 4 through first, then do them together.

1. **Check what the old install uses:**
   ```bash
   sudo -v
   ```
   ```bash
   systemctl cat isis-beam-monitor
   sudo grep -nEi '^ *(db_path|socket_path|lock_file|file|secret_file) *[=:]' /etc/isis-beam-monitor/config.ini
   ```
   - `systemctl cat` (systemctl(1)) should show one file,
     `/etc/systemd/system/isis-beam-monitor.service`, with
     `/etc/isis-beam-monitor/config.ini` in its `ExecStart=`. A second file is a drop-in,
     which would change the new unit too: remove any `User=`, `ExecStart=`,
     `WorkingDirectory=` or `ProtectHome=` from it in step 4.
   - The paths should be those in step 2 of the fresh install. One that's relative, or not
     set, is in `/etc/isis-beam-monitor` and keeps working. One in your home directory
     or the old checkout won't, as the new unit hides `/home`, and nothing outside the
     directories above can be written. In step 4, before starting the daemon, copy such
     a file (the database, above all) to the standard place and set that path with
     `sudoedit /etc/isis-beam-monitor/config.ini`.
   - `secret_file` should be unset, the unit giving the daemon the push site's secret. For
     another receiver, copy the secret into `/etc/isis-beam-monitor` in step 4, before the
     `chown`.
2. **Install the new code and user** with step 1 of the fresh install above, and its checks,
   while the old daemon runs on. Go on only once
   `sudo -u isis-monitor /opt/isis-beam-monitor/.venv/bin/isis-monitor --version` works and
   `readlink` shows a Python outside `/home` and `/root`.
3. **Stop the daemon, and keep a copy** of the old unit, config and database, root's alone
   (cp(1); `-a` keeps the owners). First, on its own:
   ```bash
   sudo -v
   ```
   Then this, once only. Repeated after step 4, it would replace the saved unit with the new
   one:
   ```bash
   sudo install -d -m 700 /root/isis-monitor-before-move
   sudo systemctl stop isis-beam-monitor
   sudo cp -a /etc/systemd/system/isis-beam-monitor.service /root/isis-monitor-before-move/
   sudo cp -a /etc/isis-beam-monitor /root/isis-monitor-before-move/etc
   sudo cp -a /var/lib/isis-beam-monitor /root/isis-monitor-before-move/lib
   sudo ls -R /root/isis-monitor-before-move
   ```
   The last should list the unit, `config.ini` and `beam_monitor.db`.
4. **Hand over the config, install the unit and the command, and start:**
   ```bash
   sudo chown -Rh isis-monitor: /etc/isis-beam-monitor
   sudo install -m 644 /opt/isis-beam-monitor/deploy/isis-beam-monitor.service /etc/systemd/system/
   sudo install -m 755 /opt/isis-beam-monitor/deploy/isis-monitor /usr/local/bin/isis-monitor
   ```
   Without the push site, delete the unit's two lines as in step 3 of the fresh install. Then:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl start isis-beam-monitor
   ```
   chown(1): `isis-monitor:` sets the group too, and `-h` leaves the target of a symbolic
   link alone. `/var/lib/isis-beam-monitor` and `/var/log/isis-beam-monitor` need no
   `chown`: when a unit starts and either belongs to another user, systemd changes the owner
   of it and everything in it (systemd.exec(5), under `RuntimeDirectory=`,
   `StateDirectory=`). If the directory already has the right owner, it leaves what's
   inside alone, so don't change only the directory yourself. If any of this step fails, roll
   back as below rather than starting again from step 3.
5. **Check it:**
   ```bash
   systemctl show -p User -p ProtectHome isis-beam-monitor
   isis-monitor status
   sudo ls -l /etc/isis-beam-monitor /var/lib/isis-beam-monitor
   sudo -u isis-monitor ls ~
   ```
   - `systemctl show` gives `User=isis-monitor` and `ProtectHome=yes`.
   - The status shows each beam's last 24 hours, with a gap only for the stop, and the runs
     that were under way.
   - The files are `isis-monitor`'s.
   - `ls ~`, which your shell makes your own home directory, must fail with "Permission
     denied". If it lists your files, your home directory is open to every user on the
     server: `chmod o-rx ~` closes it (chmod(1)).
   - A save still restarts the daemon: change a setting in `isis-monitor config` (e.g.
     `finish_warning_minutes`), save, and `journalctl -u isis-beam-monitor -n 20` shows
     "restarting daemon" and then "starting". Change it back the same way.
   - With the push site, the outage cards work: `sudo systemctl stop isis-push-site`, wait 6
     minutes for "Push site down" in Teams, then `sudo systemctl start isis-push-site`, and
     "Push site back" comes within 2 minutes. Phones get nothing while it's stopped.

From then on use `isis-monitor status` and so on, without a config path: the old checkout's
`.venv/bin/isis-monitor` can't read the config or reach the daemon from your account. Keep
that checkout until you're sure you won't roll back, as the old unit runs from it. Then
delete it, and the copy, whose config holds your webhook URLs, with
`sudo rm -r /root/isis-monitor-before-move` (rm(1)).

**To roll back,** from the same account, first on its own:

```bash
sudo -v
```

Then:

```bash
sudo systemctl stop isis-beam-monitor
sudo install -m 644 /root/isis-monitor-before-move/isis-beam-monitor.service /etc/systemd/system/
sudo chown -Rh "$USER": /etc/isis-beam-monitor
sudo rm /usr/local/bin/isis-monitor
sudo systemctl daemon-reload
sudo systemctl start isis-beam-monitor
systemctl show -p User -p ProtectHome isis-beam-monitor
```

The last should show your user and `ProtectHome=read-only`. systemd changes the owner of the
database and log back in the same way, and 2.1.1 can use the database as 2.2.0 leaves it,
so the copy of it is only for a database that's damaged. If you changed any paths in step 4,
change them back with `sudoedit` before the start. `/opt/isis-beam-monitor` and the
`isis-monitor` user do nothing by themselves, so they can stay for the next try, which needs
only steps 3 to 5, once `/root/isis-monitor-before-move` is deleted.

### Troubleshooting

- **Logs**: the daemon logs to stderr, so under systemd read them with `journalctl -u isis-beam-monitor` (add `-f` to follow); run by hand, they're on its terminal. `[LOGGING] file` adds a log file.
- **`Configuration error: …`**: the named setting is missing or out of range; see the [configuration reference](#configuration-reference).
- **`[DAEMON] socket_path … is longer than a Unix socket path can be`**: Unix socket paths are limited to 107 bytes, and a relative `socket_path` is made absolute from the config file's directory, so a config in a deep directory can exceed it. Set a shorter absolute `socket_path`.
- **`Lock file already held`**: another daemon is running with this config (or another config shares its `lock_file`).
- **`No answer from the daemon`**: check the daemon is running, and that the command runs as the daemon's user (it refuses any other, even root) with the same config file. For the service, use the installed `isis-monitor status`, which sees to both.
- **`Configuration error: Could not read … config.ini` from your own account**: the service's config is readable only by `isis-monitor`. Use the installed `isis-monitor`, not a checkout's `.venv/bin/isis-monitor`; `type -a isis-monitor` shows which you're running.
- **No live updates**: check the log for PVWS or MCR news errors; `isis-monitor reconnect` (by hand, with the config's path) forces a reconnect.

## Releases

Versions follow [Semantic Versioning](https://semver.org/) and are set in `isis_monitor/__init__.py` (`__version__`), which is shown at the foot of every Teams card and by `isis-monitor --version`. The push site is versioned separately in its own repo. To release:

1. Move the `[Unreleased]` entries in `CHANGELOG.md` into a new `## [X.Y.Z] - YYYY-MM-DD` section, noting the push site version it works with, and set `__version__` to `X.Y.Z`.
2. Commit on the release branch, then tag and push both: `git tag -a vX.Y.Z -m vX.Y.Z && git push origin HEAD vX.Y.Z`.

The release workflow checks the tag matches `__version__`, runs the linter and the tests, and publishes a GitHub release with that section's notes.
