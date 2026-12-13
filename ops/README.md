# ops/ — schedules as code (plan v2, Item 4)

The cron board used to live only in the scheduler and in an assistant's
memory. This directory makes it infrastructure: a versioned file that
says what should exist, a plan-only installer that reconciles the file
to the live board, and a dead-man's switch that flags silent jobs.

## Files

| File | What it is |
| --- | --- |
| `schedule.yaml` | The board, as code. Every live job: id, title, enabled flag, owner goal, schedule, heartbeat expectation (max lateness = 2 schedule periods), definition path. |
| `export_schedule.py` | Regenerates `schedule.yaml` from the live board. |
| `install_schedules.py` | Reconciliation plan: create / update / in-sync / drift. Plan-only; applies nothing. |
| `dead_mans_switch.py` | Liveness check: flags enabled jobs whose last run is more than 2 periods old, or missing entirely. |

## The rules that matter

- **Drift is reported, never removed.** A job that exists live but not in
  `schedule.yaml` appears in the plan as drift and produces no action.
  Nothing in this tooling can delete or disable a job.
- **System jobs are read-only here.** Jobs with `system: true` are
  runtime-managed; the installer reports differences on them as notes
  and never emits actions for them.
- **The installer never touches the live board.** It reads two files and
  writes a plan. Applying a plan is a separate, deliberate step taken
  through the scheduler tools by an operator who has reviewed the plan.

## Refresh the export

1. Get the live job list from the scheduler and save each job's
   `path` field, one per line, to a paths file.
2. Run:
   `~/.venvs/sincor2/bin/python ops/export_schedule.py <paths-file> ops/schedule.yaml`
3. Review the diff and commit it. Counts print on stderr
   (total / enabled / disabled / system) — check them against the
   scheduler's own counts before committing.

Gap closed 2026-12-13: the 25 system jobs' definition files were
generated from their live scheduler definitions into
`~/workspace/system-cron.d/` (24 `feed-pulse-*` daily files plus
`profile-image`), and the export was regenerated so those entries are
now full frontmatter entries — no `definition_on_disk: false` entries
remain on the board. Writing those files changes no job: definition
files are read-only copies of the saved definitions. If a system job's
definition file ever goes missing again, the exporter falls back to a
live-list-only entry carrying `definition_on_disk: false` plus a note,
which is the detectable signal that the gap has reopened.

## Reconcile (install)

1. Snapshot the live board in export format:
   `~/.venvs/sincor2/bin/python ops/export_schedule.py <paths-file> /tmp/live.yaml`
2. Plan:
   `~/.venvs/sincor2/bin/python ops/install_schedules.py --live /tmp/live.yaml`
3. If the plan is acceptable, emit the actions file:
   `... --live /tmp/live.yaml --emit-actions /tmp/actions.json`
4. An operator applies the `add` / `update` actions through the
   scheduler tools, one by one, then re-runs step 2 — the plan must
   come back empty (all in sync) before the change is called done.

Field notes: `enabled`, `owner`, `title`, and schedule fields are
compared. The `at` anchor of interval jobs is not compared — the
runtime picks it at creation, and comparing it would manufacture a
permanent false diff. The `at` of one-shot (runonce) jobs IS the
schedule and is compared.

## Dead-man's switch

1. Build a last-runs file: a JSON object mapping job id to the ISO 8601
   timestamp of its most recent run, from the scheduler's per-job
   status (last run time) or run records:
   `{"zoho-email-watch": "2026-12-13T02:56:00-06:00", ...}`
2. Run:
   `~/.venvs/sincor2/bin/python ops/dead_mans_switch.py --runs last-runs.json`
3. Exit code 0 means every enabled job is inside its budget (last run
   no more than 2 periods old). Exit 1 lists the late and missing
   jobs. Exit 2 is an input error. Disabled jobs are skipped — a
   disabled job is a decision, not a failure. One-shot jobs are only
   flagged if their scheduled moment passed with no run record.

Wired 2026-12-13: the `dead-mans-switch` cron runs this check every
15 minutes. Each run builds the last-runs file mechanically from the
scheduler's per-job status for every enabled job on the board, runs
the switch, and stays silent on exit 0. A non-zero exit is reported
to the main chat as a fault naming each late or missing job — that
report is the surface the healing layers (and, for founder-gated
blocks such as account actions only Court can take, Court himself)
act on. The switch only observes; it never modifies, disables, or
runs any job.

## Tests

`~/.venvs/sincor2/bin/python -m pytest tests/test_ops_schedules.py --noconftest -q`
— 16 tests covering the exporter, the installer's classification and
no-delete guarantee, and the dead-man's switch, plus a consistency
check over the committed `schedule.yaml`.
