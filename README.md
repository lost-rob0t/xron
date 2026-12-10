# xron

**Persistent one-time job scheduler** — one POSIX sh script + `jq`.

Recurring work belongs in cron or systemd timers. xron adds the one thing
they don't do: deterministic one-time jobs at an exact future timestamp,
so an agent (or a script, or you) can schedule delayed follow-ups without
deciding when the job fires. A minutely `xron tick` claims every queued
job whose `runAt` is due and dispatches it. No polling loops, no sleeping
agents; timing belongs entirely to xron.

Jobs are plain JSON files under `<root>/state/xron/<state>/`, so the queue
survives restarts and can be inspected with any editor. Missed deadlines
(host asleep, cron down) fire on the next tick, oldest first, bounded by
`XRON_MAX_CONCURRENT`.

## Quickstart

```sh
xron add --delay 3600 -- ./backup.sh --level 7      # fire in an hour
xron add --at "2027-01-01T09:00:00" --tag release -- ./cut-release
xron tick                                            # usually a cron line
xron list
xron cancel <id>
```

Wire the catch-up tick into cron (idempotent, strips its own block only):

```sh
xron install        # adds: * * * * * <path-to>/bin/xron tick
xron remove
```

On systemd hosts prefer a user timer over the crontab line — see
[Dispatch model](#dispatch-model).

## Jobs

```sh
xron add (--at ISO|--epoch N|--delay SECONDS) [--cwd DIR] [--tag LABEL]
         [--max-attempts N] [--idem KEY] [--id ID] -- COMMAND [ARG...]
```

A job is an argv array plus metadata, stored as one JSON file:

```json
{"id": "20261209-204649-29373053",
 "cmd": ["./deploy", "staging", "with conf=large"],
 "cwd": "/srv/app",
 "tag": "release",
 "runAt": 1796867809,
 "attempts": 0, "maxAttempts": 3,
 "idem": "",
 "createdAt": 1796863009, "updatedAt": 1796867809,
 "lastError": "", "doneAt": null}
```

- **argv fidelity**: the command is stored as a JSON array and replayed
  verbatim — quoting, spaces, `$`, and glob characters are never
  re-interpreted by a shell.
- **`--idem KEY`**: idempotent booking. A queued/running job with the same
  key is rescheduled instead of duplicated; a `done` job makes a repeat
  add a no-op; `failed`/`cancelled` jobs produce a fresh job. This is what
  makes "book the T-0 follow-up for X" safe to run twice.
- **retries**: a failing worker is retried with exponential backoff
  (`XRON_BACKOFF_BASE`·2ⁿ⁻¹, capped at 1 day) up to `--max-attempts`
  (default 3), then dead-lettered to `failed/` with `lastError`.
- **stale reclaim**: a job in `running/` untouched for `XRON_JOB_TIMEOUT`
  (default 2h) is requeued by the next tick, attempts+1 — a worker killed
  by a reboot is never lost. A job that goes stale until its attempts run
  out is dead-lettered, not cycled forever.
- **cancel**: queued jobs cancel immediately; running jobs honor the
  cancel at finalize (the worker itself is not killed).
- **states**: `queue → running → done | failed`, plus `cancelled`.
  `xron prune [--days N]` (default 14) drops old `done`/`cancelled`.

## Dispatch model

`xron tick` is designed to run every minute from cron/systemd and to be
cheap and idempotent:

1. **stale reclaim** (before anything else — with all slots occupied by
   dead jobs, the busy-defer would otherwise wedge the queue),
2. **slot accounting** against `XRON_MAX_CONCURRENT` (default 2),
3. **claim** every due job, oldest `runAt` first, by atomic `mv` from
   `queue/` to `running/` — the loser of a race simply skips,
4. **dispatch** each claimed job *outside the tick's own control group*:
   - systemd hosts: one transient `systemd --user` unit per job
     (`xron-job-<id>.service`), so the tick's oneshot cgroup teardown
     cannot SIGTERM the worker mid-run. (A production queue once lost
     workers to exactly this for days; never gate on
     `systemctl is-system-running` — one failed unrelated unit reports
     `degraded`.)
   - otherwise: `nohup` fallback.
5. **publish** queue/claim moves if the state dir is a nested git repo
   (`XRON_GIT_SYNC=auto` by default: only a nested `<root>/state` repo is
   committed and pushed, never the root itself; `off` disables, `on`
   forces the root repo too).

The worker is `xron run-job <id>`: it executes the job's argv (in `cwd`
when set), then finalizes — `done/`, retry-with-backoff, dead-letter, or
honor a cancel request.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `XRON_ROOT` | checkout root | state root; tests redirect the whole tree |
| `XRON_STATE_DIR` | `$XRON_ROOT/state/xron` | job store |
| `XRON_LOG_DIR` | `$XRON_ROOT/state/logs` | per-job worker logs (`xron-<id>.log`) |
| `XRON_MAX_CONCURRENT` | `2` | parallel workers |
| `XRON_JOB_TIMEOUT` | `7200` | stale reclaim age (s) |
| `XRON_BACKOFF_BASE` | `300` | retry backoff base (s) |
| `XRON_TICK_LOCK_SECS` | `120` | tick lock is stolen after this age |
| `XRON_NO_SYSTEMD_RUN` | unset | `1` forces the nohup dispatch path |
| `XRON_GIT_SYNC` | `auto` | `off`/`auto`/`on` state-repo publishing |
| `XRON_GIT_NAME`/`_EMAIL`/`_BRANCH` | `xron`/`xron@localhost`/`main` | sync identity |

## Install

Requirements: any POSIX sh (`/usr/bin/env sh`), `jq`, coreutils, and
`column` from util-linux (list output degrades gracefully without it).
Optional: `systemd-run` (dispatch), `git` (state sync), `crontab`
(`xron install`).

Nix:

```sh
nix run github:lost-rob0t/xron -- list      # ad hoc
nix profile install github:lost-rob0t/xron  # or use the flake from a checkout
```

Or just run it from a clone — the script self-locates its root.

## Agent harness runners

`runners/` ships out-of-the-box adapters for coding-agent harnesses, so a
one-time job can dispatch straight into an agent session. All adapters
share one contract: `runners/<harness> [--model M] PROMPT [EXTRA...]`,
binary resolved from a `<NAME>_BIN` override or `PATH` (exit 69 if
missing — the job retries, then dead-letters), and the harness's exit
status propagates unchanged.

| Runner | Harness invocation | `--model` |
|---|---|---|
| `runners/pi` | `pi --print` | `--model M` |
| `runners/opencode` | `opencode run` | `--model M` |
| `runners/claude` | `claude -p` | `--model M` |
| `runners/codex` | `codex exec` | `-m M` |
| `runners/zara` | `zara --agent` | forwarded verbatim (zara's `--model` is STT) |
| `runners/agent-prolog` | `agentProlog` | forwarded verbatim |

```sh
xron add --cwd ~/myrepo --delay 0 -- \
    ~/xron/runners/pi --model anthropic/claude-sonnet-4 "triage failing CI on main"

xron add --cwd ~/myrepo --at "2026-12-11T09:00:00" --idem issue-42 \
    -- ~/xron/runners/claude "implement issue #42" --dangerously-skip-permissions
```

Worker output lands in `$XRON_LOG_DIR/xron-<id>.log` alongside xron's own
finalize messages.

## Integrating an agent runner

xron is deliberately generic: a job is an argv array, nothing more. The
typical agent-harness integration is a thin shim in the consumer repo that
translates a domain vocabulary into argv and points xron at the shared
state root — for example, a duty scheduler that maps
`add --duty X --ctx Y` to `add -- <runner> X Y` while keeping prompt
validation on its side of the boundary. (This is exactly how
[starintel-ops](https://git.starintel.actor/nsaspy/starintel-ops) uses it;
its `bin/xron` is a ~60-line shim.)

Ideas this shape invites (not built in): firing a coding-agent job per git
issue with an `--idem` key per issue number so re-runs are idempotent, or
booking delayed follow-ups hours after a long agent run — anything where
*something else* should decide when, and xron owns *when exactly*.

## Development

```sh
sh -n bin/xron && python3 tests/test_xron.py   # what CI runs
shellcheck -s sh bin/xron
```

CI (`.forgejo/workflows` + `.github/workflows`) runs syntax check,
shellcheck, and the Python suite on every push. `nix flake check` builds
the package.

## License

MIT — see [LICENSE](LICENSE).
