# PearContrib

PearContrib is a local, traceable, resumable workflow for open-source
contributions. It is GitHub-oriented and runs on one machine with standard
library Python and explicit local commands. There is no hosted service.

**Status: phase 3 integration.** The durable domain core, Git/check/GitHub
adapters, publication broker, follow-up sync, CLI, real OpenCode worker adapter,
contribution skill, offline demo path, and CI are present. Remote GitHub and
OpenCode operations are exercised in tests through scripted fakes; this
repository has not performed live remote writes or billed model calls.

## The problem

Contributing safely is not just "ask a model to write code." Work must survive
restarts, avoid duplicate or unwanted PRs, preserve user edits, keep credentials
out of untrusted execution, distinguish observations from judgements, bind test
evidence to exact code checkpoints, and leave an honest audit trail when a
process, provider, or remote API fails. PearContrib makes those boundaries
explicit instead of hiding them in a chat transcript.

## Responsibilities

- **User:** chooses the contribution, approves plans and grants, acknowledges
  trusted-host execution when no isolation exists, reviews changes, and decides
  whether to publish.
- **Supervisor / assistant:** orchestrates the workflow, asks the right gates,
  and reports unknowns honestly. It does not bypass authorization or invent
  check results.
- **DeepSeek / OpenCode worker:** investigates or edits in a registered
  workspace under a model and permission policy. It is instructed not to commit,
  push, comment, create/merge PRs, self-grant authority, or certify acceptance
  checks. With host shell access that instruction boundary is not an OS sandbox,
  so host credentials must be kept out of the worker environment separately.
- **PearContrib engine / broker:** persists domain state, leases, attempts,
  budgets, snapshots, evidence, checks, reviews, operations, and artifacts;
  validates every gate independently; and performs authorized side effects.

## Actual capabilities

- **Durable SQLite core.** Schema version 6, explicit migrations, pre-migration
  backups, foreign keys, WAL, append-only events, artifacts outside SQLite, and
  state roots outside the source checkout.
- **Registered workspaces.** A path, task, repository, and owner must match an
  active registration. Workspace preparation can clone or create a local branch
  worktree; the Git checkout, fetch remote, and effective push destination are
  attested against the selected repository and recorded head. User-prepared
  checkouts remain supported.
- **Content-complete fingerprints.** Tracked worktree/index content, untracked
  files, symlinks, environment values, completeness, and checkpoint version are
  hashed. Legacy content-free checkpoints are not certified. Dirty booleans are
  never the sole description of a change.
- **Real checks with receipts.** Only stored argv commands run, under a
  `local_execute` grant and fenced leases. Output is bounded and process groups
  are stopped before slots are released. Timeout, missing executable, malformed
  state, workspace drift, and unconfirmed descendants do not certify success.
- **Bug/perf pairing.** A historical baseline remains bound to its original
  checkpoint and is explicitly paired to a current passing result under the
  accepted plan. One immutable baseline may support multiple later result
  receipts (for example a repeated final checkpoint), while each result has
  exactly one baseline and existing pairings are never rewritten. Bug test
  identity includes argv, environment, and the workspace-relative execution cwd,
  so different test directories do not pair even with identical commands. A
  historical fallback is eligible only for the exact required definition at its
  current fingerprint: changed command/cwd/env/timeout/required/expected config
  stales it. Plan criteria that require a baseline can consume the same
  validated historical pair. Bug baselines must be explicitly classified
  `target_failure`; bootstrap, environment, and unclassified failures never
  count as reproduction.
- **OpenCode V2 adapter.** Default model is exactly
  `opencode-go/deepseek-v4.1-flash`. Commands use `opencode run --format json
  --standalone`, per-process `OPENCODE_CONFIG_CONTENT` V2 ordered permissions,
  and both subprocess `cwd` and child `PWD` set to the registered workspace.
  `--session` resumes only a saved session bound to the same task/workspace.
  Global OpenCode configuration is never edited.
- **Honest protocol handling.** JSONL `step_start`, `text`, and `error` events
  are parsed; unknown future events are retained. Malformed events, missing
  sessions, provider quota/auth errors, nonzero exits, timeouts, cancellation,
  and unconfirmed process groups become failed/interrupted/blocked states. An
  exit code of 0 without meaningful protocol evidence is not completion.
- **Durable dispatch.** Intent and attempt are recorded before spawn. A unique
  per-attempt owner holds the paired heavy/task leases. Time and attempt budgets
  are checked before dispatch; token and dollar costs are explicitly unknown
  unless a provider supplies real values. Fencing prevents stale processes from
  advancing or publishing. If containment of a spawned worker cannot be
  confirmed, live leases are preserved and a reconciliation reason is persisted
  instead of letting the outer queue path release them.
- **Queue and recovery.** `worker tick` claims at most one task once; no daemon is
  required. Ordering prioritizes explicit user direction, then existing PR
  feedback, then new work with bounded ageing. Expired leases generate
  reconciliation items; expiry alone never starts a second writer.
- **Discovery and screening.** Known-issue import remains. Bounded issue search
  records query scope, completeness, truncation, unknowns, and screening
  dimensions. Candidate list/show/revisit commands do not claim issues or treat
  unassigned as available.
- **Publication broker.** Commit, fork, push, PR creation (including draft), and
  comments are separate durable operations with idempotency and reconciliation.
  Commit requires explicit paths and preserves unrelated staged content. Push
  compares the expected remote SHA and never force-pushes. Before any push it
  resolves Git's effective push destination(s), including `pushurl`,
  multiple push URLs, and `url.*.pushInsteadOf`/`insteadOf` rewrites; multiple or
  ambiguous targets are refused. The validated concrete URL must still resolve
  to itself under Git's fetch `insteadOf` rules, and any effective
  `url.*.pushInsteadOf` prefix that could match it is conservatively rejected as
  a possible second push rewrite (the uncomputed target is never invented). A
  second, layered rewrite is rejected with a blocker instead of being used for
  remote-SHA reads or the push. The stable concrete URL is revalidated
  immediately before transport and after the push before success is recorded.
  A recorded fork destination must match
  the recorded head (not merely the upstream fetch URL), while an upstream fetch
  URL remains allowed. When a contribution destination is recorded, every
  publish coordinate (workspace, remote, branch, base, upstream owner, head
  owner/repository) must match it; changing the target requires an explicit new
  `workspace destination`/record step. The same push-target validation applies
  to a user-prepared registered workspace with no destination row. Fork
  idempotency is scoped to the authenticated account as well as the upstream, so
  a receipt from one login is never replayed for another. Merge, force-push, and
  delete are unsupported.
- **Review, sync, and follow-up.** Checks are separate from reviews. New remote
  head/CI state stales local evidence. Sync captures checks, statuses, reviews,
  requested reviewers, and review comments; missing CI is never green. PR
  creation records follow-up/waiting state and a next action.
- **Backup, restore, export, doctor.** Backups use the SQLite backup API plus a
  consistent artifact snapshot. Restore targets an empty state root. Export
  redacts common secrets and contains no runtime database or logs.

## Full lifecycle

1. Screen or import a candidate, assess it, and create a task.
2. Prepare/register a workspace; record the contribution destination.
3. Investigate dedup/policy; record overlap disposition and plan criteria.
4. Accept a plan and advance to implementation.
5. Dispatch OpenCode with an explicit model, workspace, session policy, and
   execution boundary. The worker edits/tests; publication authority stays with
   the broker and user regardless of host-shell availability.
6. Review the worker result. Commit explicit paths when needed, then run
   independent checks with receipts at the final checkpoint; classify a bug
   baseline and pair the historical baseline to that current passing result.
7. Record an explicit fingerprint-bound review. `verify` independently checks
   plan, evidence, reviews, checks, authorization, freshness, and fencing.
8. Refresh checks/evidence/review if the checkpoint changed, then publish with
   separate grants. Use `--dry-run` first.
9. Sync PR checks/reviews on demand, address feedback, and archive only with an
   explicit terminal outcome.

## Recovery and rollback

- `recover` expires overdue leases and flags interrupted attempts/operations.
- An expired lease creates a reconciliation item; it does not prove the old
  process stopped. Use `admission.confirm_lease_stopped` with explicit evidence
  before admitting that owner again.
- Unknown remote effects are never retried blindly; reconcile them first.
- `pause`/`cancel` stop the recorded worker process group when identity can be
  confirmed, preserve files, and reclassify pending remote operations as unknown.
- If process identity cannot be confirmed, PearContrib refuses to signal a
  possibly reused PID and reports a blocker.
- `backup` and `restore` cover SQLite and artifacts. Keep runtime state outside
  the checkout.

## Local cleanup

`repo prune` frees disk space for contributions that stopped progressing. A
repository is stale when no durable activity (tasks, events, workspaces,
registrations) is recorded within `--stale-days` (default 14). Only paths that
were registered as workspaces or contribution destinations are considered.
Nothing is deleted by default: the command reports candidates and requires
`--apply`. A directory is removed only when it is a clean Git checkout root, on
a branch rather than a detached HEAD, and its HEAD is already contained in a
remote-tracking branch as of the last fetch. Uncommitted changes, unpushed
commits, missing paths, non-Git directories, paths containing the state root,
home directory, working directory, or the PearContrib checkout, and
repositories with a queued or running task are reported and left untouched.
Deletion releases the worktree registration, records a `worktree.pruned` event
for each registration and a `repository.pruned` event, and prunes the stale
administrative entry of a deleted `git worktree`. Repository and task records
remain for history and deduplication; only local directories are removed.

```bash
PYTHONPATH=src python3 -m pearcontrib --state-dir STATE repo prune
PYTHONPATH=src python3 -m pearcontrib --state-dir STATE repo prune --apply
```

## Installation and state

There are two supported invocation styles.

**Source checkout (no install).** Run from the PearContrib checkout with `src`
on `PYTHONPATH`. This works from any terminal but the module path depends on the
checkout location:

```bash
cd /path/to/PearContrib
PYTHONPATH=src python3 -m pearcontrib --help
PYTHONPATH=src python3 -m pearcontrib --state-dir /path/to/state doctor
```

**User-managed virtual environment (recommended for the Skill).** Install into a
venv you control. PearContrib never installs itself globally or edits your shell
configuration:

```bash
python3 -m venv ~/.local/share/pearcontrib-venv
~/.local/share/pearcontrib-venv/bin/pip install /path/to/PearContrib
~/.local/share/pearcontrib-venv/bin/pearcontrib --help
```

Either add `~/.local/share/pearcontrib-venv/bin` to `PATH` yourself or use the
absolute executable path. The installed `pearcontrib` command works from any
workspace; state is selected independently with `--state-dir` or
`PEARCONTRIB_HOME`. Do not assume the current directory is the PearContrib
checkout.

State root precedence is explicit `--state-dir`, `PEARCONTRIB_HOME`,
`XDG_DATA_HOME/pearcontrib`, then `~/.local/share/pearcontrib`. A root inside the
PearContrib checkout is refused. Runtime state, artifacts, logs, credentials,
and databases are not tracked.

## Authorization

With no grant, only reads are allowed. Grants bind identity, repository identity,
task, plan, fingerprint, target, actions, expiry, and revocation. Rechecking
happens when an effect starts and when its receipt is recorded.

```bash
PYTHONPATH=src python3 -m pearcontrib --state-dir STATE grants create \
  --identity alice --repository-id REPO --task TASK --plan PLAN \
  --actions read local_execute commit fork push create_pr comment rerun_ci
```

`deliver` implies commit/fork/push/create_pr/comment/rerun_ci, never merge,
force-push, or delete. `local_execute` covers configured checks and explicitly
acknowledged host worker execution. Host worker execution also requires the
explicit `--trusted-host` acknowledgement; an external isolated runner can be
configured with a validated argv via `--isolation-command`.

## CLI reference

Global `--state-dir`/`--home` and `--json` are accepted before or after the
subcommand. Ordinary failures return nonzero status; JSON failures are structured.

```text
version, doctor, recover, backup, restore
repo add/list/prune
discover, screen, candidate list/show/revisit, triage
task create/list/show/advance
workspace record/list/release/prepare/destination
investigate, overlap
plan show/create/accept
check add/list/run/show/classify/pair/pairs
worker run/tick/resume/stop, queue tick
review record/list/item list/item mark
verify
fork
commit
deliver
comment, sync, monitor release
status, resume, pause, cancel, archive
export
grants create/list/revoke
operations list/reconcile
```

`domain stage`, `execution status`, `check status`, and terminal outcome are
separate dimensions. Creating a PR is not terminal.

The walkthrough below uses portable placeholders and no real remote effects.

## Contribution skill

`skills/contribute/SKILL.md` is the shipped workflow skill. It uses the actual
CLI commands above and documents screening, value/cost assessment, dedup,
reproduction, planning, implementation, independent review, verification, and
follow-up. The Skill invokes the installed `pearcontrib` command so it can run
from any contribution workspace.

OpenCode discovery is a user-managed step. PearContrib never copies files into,
links, or edits user skill or OpenCode configuration automatically. The Skill ID
is derived from the directory path: `skills/contribute` becomes `contribute`;
the frontmatter `name` is not the ID. Supported discovery locations include
`~/.config/opencode/skills`, the compatibility paths `~/.claude/skills` and
`~/.agents/skills`, and project `.opencode/skills` directories. Alternatively,
point OpenCode explicitly at this checkout in its config:

```json
{"skills": ["/path/to/PearContrib/skills"]}
```

Review the Skill before enabling it. If you use the source-checkout invocation
instead of the installed console entry point, run it from the PearContrib
checkout with `PYTHONPATH=src`; the two styles are intentionally distinct.

## Safe offline demo

Use temporary state and local Git fixtures; use a fake `gh`/OpenCode adapter in
tests. A practical manual preview is:

```bash
PYTHONPATH=src python3 -m pearcontrib --state-dir /tmp/pearcontrib-demo repo add \
  --owner example --name widget --github-id 123 --default-branch main
PYTHONPATH=src python3 -m pearcontrib --state-dir /tmp/pearcontrib-demo task create \
  --repository-id REPO --kind docs --title "Demo task"
PYTHONPATH=src python3 -m pearcontrib --state-dir /tmp/pearcontrib-demo workspace record \
  TASK --path /tmp/widget-worktree --owner alice
PYTHONPATH=src python3 -m pearcontrib --state-dir /tmp/pearcontrib-demo status TASK
PYTHONPATH=src python3 -m pearcontrib --state-dir /tmp/pearcontrib-demo export TASK --format json
```

The integration tests additionally cover discovery/import, investigation,
accepted plans, worker dispatch against a fake executable, feature and bug CLI
journeys, a real baseline receipt before a tracked fix, explicit
classification/pairing, review, verification, dry publication, authorized fake
publish, draft PR creation, feedback sync, pause/resume of a saved session, and
merged archive. The bug journey commits only fixture files and uses a fake
`gh`/OpenCode adapter; it performs no real remote or model effect.

## OpenCode V2 details

The adapter uses only per-process configuration:

- `OPENCODE_CONFIG_CONTENT` contains V2 JSON with an ordered `permissions` array.
  V2 evaluates rules in order and the last match wins.
- `agents.<id>.permissions` carries custom agent rules.
- The policy starts with explicit default-deny, then allows the minimum needed
  routes. Internal V2 read/edit resources are location-relative (for example
  `.`, `README.md`, and `src/app.py`), so the generated rules allow those forms
  and additionally recognize the canonical workspace absolute path. External
  absolute resources are denied, with explicit root and nested denials for
  Git metadata, SSH/cloud credentials, `.env`, and OpenCode/gh configuration.
  Search uses the real V2 `glob`/`grep` actions (their resource is a
  pattern/regex, not a target path), MCP denies cover `<server>_<tool>` actions
  through the default deny, and Code Mode uses `execute`. Investigation denies
  shell/edit and all unknown/network-capable routes. Implementation keeps
  workspace edit plus `shell` for the explicitly trusted-host or isolated-runner
  case, but denies subagents, execute, external-directory access, and sensitive
  paths. `--auto` and global `--continue` are never used.
- `extra_env` may not override canonical `PWD` or `OPENCODE_CONFIG_CONTENT`;
  such an attempt is rejected instead of silently changing execution context.
- The command sets both `cwd` and child `PWD` to the registered workspace. The
  inherited `PWD` is not trusted.
- Saved sessions are per task/workspace. A session bound to another workspace is
  rejected.
- If the provider returns an error with exit 0 (for example
  `provider.quota`, status 402), the attempt is failed/blocked, not successful.
- Successful V2 runs may end with a final assistant `text` record and no
  terminal `step_finish`; that exit-0/session/text result is accepted only as a
  worker return-for-review signal. It never certifies contribution checks.
  Error, quota, cancellation, timeout, malformed, and incomplete captures still
  fail conservatively.

The default route is exactly `opencode-go/deepseek-v4.1-flash` because the
non-Go route failed with HTTP 402. A different model is allowed only as an
explicit user override; there is no silent fallback. Quota/auth failures are
reported precisely and are resumable after the user fixes the provider state.

## Trust boundary and isolation

Text permission rules and stripped environment variables are **not an OS
sandbox**. A process running on the host can still reach host resources reachable
under the OS account. Host worker execution therefore requires an explicit
trusted-host acknowledgement and a `local_execute` grant. An external isolated
runner can be supplied as validated argv; if isolation is required but no runner
is available, PearContrib returns a blocker instead of silently falling back.
GitHub/Git credentials should be kept out of worker execution where real
isolation supports that. In trusted-host mode, the worker is not described as
securely sandboxed. Implementation mode intentionally allows `shell`, so host
commands are possible; PearContrib does not claim the worker is technically
unable to run `git commit`, `git push`, or `gh` if host credentials are exposed.
Publishing remains a separate broker/user decision, and credentials should be
removed from the worker's reachable environment/account when that distinction
must be enforced.

## Data, platform, and security notes

- The handoff prompt and any files the worker reads are sent to the configured
  model provider. PearContrib does not upload the SQLite database or artifacts
  as a bundle. Treat source code and issue text as data leaving the local machine
  when a remote model route is selected.
- State, artifacts, worker JSONL logs, and databases stay outside the checkout.
  The public repository contains no personal host paths, account IDs, tokens, or
  generated logs.
- SQLite and filesystem behavior is supported on Linux and macOS. Windows
  process-group containment is conservative: direct process control is used and
  no robust tree-kill claim is made without platform support.
- Local commands use argv arrays, explicit cwd, no shell, finite timeouts, and
  bounded output. `SubprocessRunner` starts a private process group on POSIX.
- Worktree registration prevents arbitrary `--workspace` values; it is not a
  whole-machine sandbox.
- CI never needs secrets, remote models, or live GitHub writes.

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

The suite uses `unittest`, real temporary Git/SQLite, scripted fake `gh`, a fake
OpenCode executable, and temporary state roots. It performs no network access,
GitHub writes, or billed model calls.

## Limits

- OpenCode adapter behavior is verified against scripted JSONL event fixtures and
  temporary fake executables; live provider behavior remains environment-dependent.
- GitHub writes are exercised through fake adapters unless the user explicitly
  runs a granted command against a real authenticated `gh`.
- Explicit local fixture/source attestation is marked `local_only`; it is not a
  proof of a live GitHub publication target, and a local-only push target cannot
  back a GitHub pull request.
- No daemon or background CI watcher is started. Sync is on-demand and requires
  monitor ownership.
- Merge, force-push, remote deletion, and bulk claiming are intentionally
  unsupported. `repo prune` removes only local checkouts, never remote refs.
- Token and dollar costs are unknown unless a provider returns real values; no
  synthetic costs are fabricated.
- Perf profiles require baseline/result evidence but no statistical threshold is
  imposed in this phase.
- Archive retention preserves active tasks and untracked files; cleanup is not a
  destructive reset/stash/clean operation.

