# Dark Factory manual

## Purpose and seat ownership

The factory uses three distinct BAND seats and a one-way delivery loop:

1. **Planner** turns the supplied task/spec into a small ordered plan with
   observable acceptance checks and hands the next work item to Builder.
2. **Builder** implements one scoped item, runs its checks, records the full
   revision and evidence, then hands the candidate to Checker.
3. **Checker** independently runs the required checks and reports PASS or a
   reproducible failure. A failure returns to Builder; no release is called
   complete until a Checker PASS is recorded.

The active mandates are `mandates/planner.md`, `mandates/builder.md`, and
`mandates/checker.md`. Their harness/model declarations reflect the configured
seat metadata (`copilot-sdk`, model setting `default`). The Indonesian files
under `mandates/legacy-templates/` are archived templates, not additional
configured seats.

## Stand it up

Requirements: BAND Desktop with three distinct seats, Python 3.12+, Git,
Docker running, the official kickoff checkout, and a clean result repository.
Keep credentials outside the public repository. Configure each seat with its
matching active mandate and add all three seats to one room before dispatch.

The Codespaces helper is `scripts/codespace-setup.sh`; inspect it before use
because it installs the BAND CLI and may start device sign-in. It is not needed
to build or run the Exposure services.

Use one room and one result repository. For each stage, send the complete task
and that stage's spec to the team. Do not expose a later-stage spec until the
previous folder is final. Planner owns the plan/handoff, Builder owns the
implementation, and Checker independently verifies it. Preserve review
findings and fixes in the room and Git history.

## Build and run each stage

Each service is self-contained and has its own `Dockerfile` and `RUN.md`.
Build and run the stage you want:

```sh
docker build -t exposure-stage-1 ./stage-1
docker run --rm -p 8080:8080 -v exposure-stage-1-data:/data exposure-stage-1
```

Repeat with `stage-2`, `stage-3`, or `stage-4` and a matching image/volume
name. Stop one stage before starting another on port 8080. Open
`http://localhost:8080/dashboard` when that stage includes the dashboard.
Follow the selected folder's `RUN.md` for its state path, defaults, and API.

With the kickoff repository on disk, run the cumulative official checks from
the root of this repository:

```sh
PYTHONPATH=/path/to/kickoff python -m harness.cli run \
  --track exposure --repo . --stage 1 --mode isolated
PYTHONPATH=/path/to/kickoff python -m harness.cli run \
  --track exposure --repo . --stage 2 --mode isolated
PYTHONPATH=/path/to/kickoff python -m harness.cli run \
  --track exposure --repo . --stage 3 --mode isolated
PYTHONPATH=/path/to/kickoff python -m harness.cli run \
  --track exposure --repo . --stage 4 --mode isolated
```

Use a unique `--out` directory for each recorded run. For final package
verification, use `--all` against a fresh clone. Isolated mode matches the
judging network constraints. The shipped suites are only a portion of judging;
read each stage spec for requirements not covered by the shipped tests.

## Design and verification choices

- Each stage remains a complete, buildable service; later stages extend earlier
  behavior rather than replacing every folder with the final implementation.
- Docker isolates the implementation from the host and makes each `RUN.md`
  reproducible. Persistent state is mounted in a named volume.
- Planner, Builder, and Checker have separate responsibilities so the author
  of a change does not certify their own work.
- Checker uses a fresh isolated harness run and records exact pass counts.
  Packaging review also checks a fresh repository clone, JSON structure,
  credential patterns, PDF readability, video duration/playback, and public
  repository visibility before a push.

## Failure caught and recovery

The initial Stage 4 implementation returned `422 validation_failed` when
importing a v4 export containing both an acceptance and a severity amendment.
The Stage 3 compatibility projection compared a stored exposure's original
`fix_by` with its advisory's amended severity. Builder changed the projection
to recompute that compatibility field from the current severity. The focused
acceptance/amendment export-import test then returned HTTP 204, and Checker
independently reran the official isolated harness and that focused replay.
The fix is commit
`271e2ceca27668a51c54ef79f1b1b4e3392f1b25`; the original Stage 4 delivery
commit is `c524186f07003f8318616faa60a3efcf7faf657e`.

## Results and measured usage

Official isolated shipped-check results:

| Stage | Passed | Highest contiguous stage |
|---|---:|---:|
| 1 | 8/8 | 1 |
| 2 | 12/12 | 2 |
| 3 | 6/6 | 3 |
| 4 | 6/6 | 4 |

Harness: `copilot-sdk` for all three active seats. The configured model value is
`default`; no more specific concrete model ID is recorded in the seat
configuration available to this package. The official `harness usage` command
only reads Claude Code and Codex logs. It found no such sessions for this
workspace; therefore this repository does not claim seat token totals or model
spend. `usage.json` preserves the command's output and records the model/token
gap rather than estimating it.

`evidence.json` records wall-clock intervals from the owner dispatching each
stage to the final Builder completion report, as timestamped in the supplied
CLI transcript. They include review/fix cycles and idle time; they are not
model-generation time or paid usage.

## Costs and trade-offs

No paid API use, per-model token totals, or spend totals were available in the
official usage source for these `copilot-sdk` seats. Do not interpret an empty
model-token section as zero model consumption. The factory prefers an
independent review and repeated isolated checks over the fastest possible
single-agent completion; this adds elapsed review time but caught the Stage 4
import regression before finalization.

## Submission evidence

The owner's full 3,274-message paginated CLI transcript is preserved unchanged
as `room-cli-export.original.json`. `scripts/normalize-room-cli.py` maps its
snake-case message keys to the local checker contract in `room.json`; message
content, values, timestamps, and order remain unchanged. The room ID and
participant roster come from source room/membership metadata. The CLI source
does not provide an export timestamp or thread IDs, so those remain `null`;
`filters` is empty and `scope` is `full` because this is the complete,
unfiltered transcript. The wrapper is explicitly marked as normalized CLI
evidence, not a Band Console download. The owner reports that the actual
Console export remains browser-only and could not be transferred. Run the
normalizer from the repository root to reproduce the wrapper. `usage.json`
likewise reports only factual usage and does not infer agent token or spend
totals.

The short MP4 is a replay assembled from genuine timestamped room messages,
official harness results, and a live Stage 4 dashboard capture. It is not a
slideshow-only substitute. It identifies the preserved CLI transcript source
explicitly. `SUBMISSION.md` records the event-hub title, summary and current
check/review status.
