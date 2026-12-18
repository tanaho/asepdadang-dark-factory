# Asep Dadang — Dark Factory Exposure

This repository contains a four-stage Exposure service and the reusable
Planner–Builder–Checker workflow that built and reviewed it in BAND.

## What is here

- `FACTORY.md` explains seat ownership, setup, design trade-offs, the Stage 4
  failure caught during review, and how to run every stage.
- `mandates/` contains the three active, generic seat mandates. Historical
  Indonesian-language templates are kept separately in
  `mandates/legacy-templates/` and are not represented as active seats.
- `stage-1/` through `stage-4/` are complete independent service folders.
- `scripts/codespace-setup.sh` is the Codespaces setup helper.
- `room-cli-export.original.json` preserves the owner's complete paginated CLI
  transcript byte-for-byte. `scripts/normalize-room-cli.py` maps its field names
  into the local checker contract in `room.json`; it preserves message values,
  order, and timestamps. The normalized file is still derived CLI evidence,
  not an untouched Band Console download.
- The owner reports that the Console full-session download remains only in the
  browser because transfer to Codespaces is blocked. The normalizer records
  unavailable export/thread timestamps as `null` and documents the derived
  unfiltered scope and membership roster; it does not invent message content.
- `usage.json` is generated with the official harness usage command. That
  command reads Claude Code and Codex session logs; the BAND seats used
  `copilot-sdk`, so no seat token totals are available from that command.
- `SUBMISSION.md` contains the event-hub title, summary, description, and
  checklist. `presentasi.pdf` and the short MP4 are required event media.

## Stage results

The official isolated Exposure harness passed the shipped checks for all four
stages:

| Service folder | Checks passed | Claimed stage |
|---|---:|---:|
| `stage-1/` | 8/8 | 1 |
| `stage-2/` | 12/12 | 2 |
| `stage-3/` | 6/6 | 3 |
| `stage-4/` | 6/6 | 4 |

Highest contiguous stage: **4**. This shipped harness is directional feedback,
not the organizers' full judging suite.

The stage artifacts were copied from `/workspaces/band-work/result` at
`271e2ceca27668a51c54ef79f1b1b4e3392f1b25`. Earlier Stage 4 commit:
`c524186f07003f8318616faa60a3efcf7faf657e`.

## Run a stage

Each folder includes its own `Dockerfile` and `RUN.md`. For example:

```sh
docker build -t exposure-stage-4 ./stage-4
docker run --rm -p 8080:8080 \
  -v exposure-stage-4-data:/data exposure-stage-4
```

Open `http://localhost:8080/dashboard` for the dashboard where provided.
Consult that stage's `RUN.md` for ports, state volume, and API details. Stop
the container before using port 8080 for another stage.

## Verify the package

From the repository root, with the official kickoff checkout available:

```sh
PYTHONPATH=/path/to/kickoff python -m harness.cli check . --track exposure
PYTHONPATH=/path/to/kickoff python -m harness.cli run \
  --track exposure --repo . --all --mode isolated
```

To reproduce the documented wrapper from the preserved source, run
`python scripts/normalize-room-cli.py`. This conversion makes no claim that the
result is an untouched Console export. Run the package check on a fresh clone
and have Checker independently approve the evidence before submission.

## Event submission

See `SUBMISSION.md` for the title and summary limits, deadline, YouTube-link
placeholder, media requirements, and submission checklist.
