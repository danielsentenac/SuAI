# SuAI

A read-only supervisor for the vacuum system of a gravitational-wave interferometer.
It follows a few thousand slow-control channels, keeps its own history, and warns by
email when something starts to go wrong.

SuAI watches and warns. It never sends a command to the plant.

## How it works

```
 channel server (HTTP, read-only)
            |
            v
   buffer  ->  local store (1 s raw files, per-minute statistics in SQLite)
            |
            +--> status watch     ->  weekly and monthly report by email
            +--> leak watch       ->  daily, mail on change
            +--> pressure watch   ->  hourly, mail on new episode
            +--> repeated dips    ->  hourly, mail once per repetition
            +--> clean-room watch ->  daily, mail on change
```

The supervisor runs on a small dedicated computer on the control network. The
laptop holds the code and deploys it with one script.

## What it watches

The work is organised by task; the weekly and monthly reports follow the same order.

| Task | Sub-task | Module | What it looks for |
|---|---|---|---|
| 1. Vacuum | Leaks | `suai/leakwatch.py`, `suai/leak.py`, `suai/rga.py` | Slow rise of the air peaks (masses 28, 32 and 14) against water (mass 18) on each residual gas analyser, from daily medians. Also flags an analyser that gives no real spectrum. |
| | Pressures | `suai/pressurewatch.py` | Any abnormal rise on a UHV gauge, set against the state of the separation valves and the logbook. A closed valve with one side vented gets special attention. |
| | Repeated dips and peaks | `suai/repeats.py` | Any gauge of the plant that leaves its level by a small amount and comes back to it, three times alike in 72 hours: far inside every limit, so no other watch sees it. |
| | Valves, instrument statuses, communication statuses | `suai/statuswatch.py`, `suai/status.py` | Any status channel leaving its normal value, from the rules in `config/status_rules.csv`, grouped by sub-task. |
| 2. Clean rooms | Central building | `suai/cleanwatch.py` | Door openings seen as dips of the differential pressure between each clean room and the main hall, set against the particle counters, the logbook and the wind. Checks that the hall stays above outside pressure. |
| | Every building | `suai/cleanwatch.py` | Mean and highest particle counts and the instrument status of each fixed counter; mobile counters when in use. |
| 3. O2 sensors | | `suai/o2watch.py` | Alarms and system statuses per building, lowest reading, sensors whose status differs, and ageing: a sensor drifting down or away from its neighbours. |
| 4. Nitrogen tanks | | `suai/tanks.py` | Level, refills, consumption between refills and their evolution over the years; a warning when a tank runs low. |
| 5. Power supplies | | `suai/ups.py` | Battery charge, remaining time, minutes on battery, for each UPS. |
| 6. Air conditioning | | `suai/hvac.py` | Regulation loops away from their setpoint, regulators at their limit, controller alarms. |

Every finding is compared with what people wrote in the logbook at that time, so a
report says either which intervention explains it or that nothing does.
The weekly and monthly reports also set each group of mailed alerts against the logbook
entries and comments that name the same place (`suai/logcross.py`, `config/places.csv`):
which entry explains it, or that no entry speaks of it.

## Layout

```
suai/      the package: buffer, store, the watches, the mailer
config/    channel list, status rules, gauge and valve topology, clean rooms,
           known interventions
deploy/    systemd units and the deploy script
tools/     archive extraction, logbook reader, replay and plotting scripts
tests/     unit tests
reports/   figures and the clean-room schematic
```

## Running it

Requirements: Python 3.10 or later, NumPy. Tests need pytest.

```sh
python3 -m pytest -q tests
```

Acquisition and status, as long-running services:

```sh
python3 -m suai.buffer run --channels config/channels.txt --data /var/lib/suai
python3 -m suai.statuswatch run --data /var/lib/suai
```

Periodic jobs, normally started by the systemd timers in `deploy/`:

```sh
python3 -m suai.leakwatch daily --data /var/lib/suai --interventions config/interventions.csv
python3 -m suai.pressurewatch run --data /var/lib/suai --config config
python3 -m suai.cleanwatch daily --data /var/lib/suai --config config/cleanrooms.csv
python3 -m suai.statuswatch report --data /var/lib/suai
```

Add `--mail FILE` to a job to send its findings; the file holds the sender, the
recipients and the mail server. It is not part of this repository.

To look at the current state without saving or mailing anything:

```sh
python3 -m suai.buffer status --data /var/lib/suai
python3 -m suai.leakwatch status --data /var/lib/suai
python3 -m suai.cleanwatch show --data /var/lib/suai --hours 6
```

## Web site and history of reports

Every report sent is stored in `reports.sqlite` (`suai/reportdb.py`). `tools/build_site.py` writes a folder of
plain pages: a landing page, one page per task, and the weekly and monthly reports. It runs after the daily jobs
and after each report. `tools/publish_site.sh` copies that folder to a web server (`SUAI_SITE_SSH` and
`SUAI_SITE_DIR` in `site.conf`).

## Learning week after week

The supervisor keeps what it learns in `knowledge.sqlite`, next to its data. Two layers:

- **Habits**, by code (`suai/knowledge.py`): after every report, for each status, in which weeks it left its
  normal value, how often and for how long.
- **Notes**: facts about the tasks, in sentences. A person adds one with
  `python3 -m suai.knowledge add --who "Your Name" --task VACUUM --item CHANNEL "text"`. The language model proposes others. Every note and every decision holds the name of a person.
  A proposal changes nothing until a person accepts it (`accept N`, `refuse N`); lines of a report that name
  the channel of an accepted note are marked `[known: note N]`.

A language model runs on the supervisor computer itself (`suai/llm.py`, served by Ollama on the local address
only, unit `suai-llm`). For each weekly and monthly report it reads the report built by code, the habits, the
accepted notes and its previous syntheses, then writes a short synthesis for the top of the report and proposes
at most five notes. It has no tool: it cannot read a channel or act on anything, and nothing leaves the
computer. The chapters written by code remain the reference. Without a model the reports are simply sent
without synthesis. The model is chosen by `SUAI_LLM_MODEL` in the report units.

The model may also propose to lower the level of an alert that is raised again from one week to the next (HIGH
to MEDIUM or LOW, MEDIUM to LOW; `suai/tuning.py`, file name `alert_levels`): the program finds the alerts
raised in the last 7 days and in the 7 days before, per unit when the mail names its units, and the model says
which ones repeat with nothing new. A person accepts or refuses on the knowledge page; an accepted change can be
reverted there, and the report says when a lowered alert has not been raised for four weeks. A mail naming
several units keeps the highest level among them. Safety actions and oxygen alarms never change level.

Once a day the model also groups the alerts of the day before into incidents, one per cause (`suai/incidents.py`,
page `incidents.html`; nothing is mailed). It receives the alerts, the status events, the lowest battery charge of
each UPS, what feeds what (`config/feeds.csv`, to be corrected by the people in charge), the notes people taught
and the earlier incidents still open. The program checks the answer: every alert is in exactly one incident, a
statement that quotes a time or a unit absent from the material is dropped, a cause without a fact that shows it
is given as not known. The days an alert was seen before come from the alert log, not from the model. The digest
of a day is made by the daily run of the site, or by `python3 -m suai.incidents run --day 2026-12-22`.

To install the model server: unpack the Ollama release for your architecture into the folder `ollama` next to
the project folder, pull the model, and deploy.

## Replaying the past

The detectors can be run over the long-term archive to check them against known
events before trusting them on live data.

1. On a machine that can read the archive, extract per-minute day files with
   `tools/extract_trend.py GPS_START GPS_END OUTDIR CHANNEL_LIST`.
   Set `SUAI_TREND_FFL` to the frame-file list of the archive first.
2. Copy the day files to the laptop.
3. Replay:

```sh
python3 -m suai.leakwatch seed --archive DIR --data SCRATCH
python3 -m suai.pressurewatch replay --archive DIR
python3 -m suai.cleanwatch replay --archive DIR --scratch SCRATCH
```

## Setting your addresses

No address of a real installation is stored in this repository. Yours go in one
file, `site.conf`, which git ignores:

```sh
cp site.conf.example site.conf      # then edit site.conf
deploy/configure.sh --check
```

`site.conf` holds the channel-servlet URL, the logbook URL, the ssh targets of the
supervisor computer, the service account, the install folder and the mail settings
file. `deploy/configure.sh` refuses to go on while an example address is left,
writes the systemd units for your account into `deploy/build/`, and with `--check`
tests that the servlet and the supervisor answer. The Python code reads `site.conf`
itself; an environment variable of the same name takes precedence.

## Deploying

`deploy/deploy.sh` runs `configure.sh`, copies the package, the configuration and
`site.conf` to the supervisor computer, installs the units and restarts the
services.

## Configuration files

| File | Content |
|---|---|
| `channels.txt` | Channels the buffer records. |
| `status_rules.csv` | One rule per status channel: the normal value or range, and a label. |
| `gauges.csv` | Pressure gauges, their status channel and the volume they belong to. |
| `gauges_more.csv` | The other gauges of the plant, followed for repeated dips and peaks only. |
| `separation.csv` | Separation valves and the two volumes each one separates. |
| `cleanrooms.csv` | Clean rooms: differential-pressure channel, particle counters, logbook keywords. |
| `places.csv` | Places of the site: how each shows in the names of units and in the words of the logbook. |
| `interventions.csv` | Known interventions to mask in the leak trend. |

## Limits

- Detection thresholds were set on a few weeks of data and a handful of known
  events. Expect to tune them.
- The logbook cross-check reads timed lines of operator reports. Work listed
  without a time is not matched.
- A room with no overpressure gives no door signature; the watch says so rather
  than reporting zero openings.
