# Asep Dadang's Exposure Dark Factory

## A three-seat delivery loop

Planner writes a bounded plan and acceptance checks. Builder implements and
records evidence. Checker independently runs the official isolated harness.
Failures return to Builder; a release requires Checker PASS.

## Four cumulative services

The package contains four separate, runnable Docker services. Each later stage
extends the earlier Exposure API and is checked against all earlier stages.

## Verified result

Official isolated harness on the packaged folders: Stage 1 8/8, Stage 2 12/12,
Stage 3 6/6, Stage 4 6/6. Highest contiguous stage: 4.

## A real review caught a regression

An acceptance-plus-severity-amendment v4 export initially failed import with
HTTP 422. Builder corrected the Stage 3 compatibility projection; the focused
roundtrip then passed, and Checker reran the isolated harness independently.

## Usage evidence and limits

The seat configuration records `copilot-sdk` and the model setting `default`.
The official usage collector reads Claude Code and Codex session logs; it found
zero supported sessions here. Token totals and model spend for these seats are
therefore unavailable, not zero. Stage wall-clock intervals are listed in
`evidence.json` and include review and idle time.
