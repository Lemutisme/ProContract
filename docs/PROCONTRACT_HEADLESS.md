# Headless ProContract for a host that isolates its workers

[Documentation](README.md) · [Native task lane](PROCONTRACT_NATIVE_LANE.md) ·
[Launcher guide](../scripts/PROCODEX.md)

[`scripts/procodex_headless.py`](../scripts/procodex_headless.py) runs ProContract tasks without a terminal, for a
host that already gives each worker its own machine or container, its network policy and its tools. It drives
`codex app-server` with the native extension on and adapts transport only. Drafting, Issue, checks, review, repair,
succession and rest are the lane's, as under `procodex`. It sends no Discharge.

## Commands

```sh
procodex_headless.py run    --config CONFIG.json --task-key KEY --prompt-file PROMPT
procodex_headless.py resume --config CONFIG.json --session ID --task-key KEY [--task-prompt-file PROMPT]
                            [--expect-snapshot SHA256] --prompt-file PROMPT
procodex_headless.py version
```

- `run` starts a new session and its first task, named KEY, from PROMPT. An earlier session's state under the same
  directory is moved aside, never reused.
- `resume` names the task it serves. When that is the session's current task and its first turn took effect, it gets
  one more turn under the same Contract, with PROMPT as input. Otherwise it starts as the session's next task, from the
  task prompt: a new thread, so the lane issues a new Contract from that intake. An earlier task is never reopened.
- A task's first turn is marked sent before it is requested and started once the app-server confirms it. When a
  retry finds it sent but unconfirmed (the process died, or the confirmation was lost), the turn took effect if the
  lane recorded its intake, the Contract has events, or Codex kept the thread's rollout: the task continues, and a
  thread that then cannot be resumed fails the run. Only when none of these exists, which shows that nothing was
  issued, does the task start again in a new thread (Codex keeps no thread before its first turn). So neither a
  failed start nor a lost confirmation ever issues a second Contract for one key.
- A continued task whose first turn reached Codex but which the lane never admitted (the process died before the
  lane committed its intake) gets its original intake again as the next turn, not PROMPT: the lane takes that turn's
  text as the task's intake. The intake is checked against the SHA-256 recorded when it was first sent; a different
  one (another task prompt or config) fails the run as a state error. A task that starts again in a new thread is held
  to the same check before anything about it changes: once a task recorded its intake, or the intention to send one,
  it never takes another intake, and a missing digest is a state error too.
- A run first makes itself the session's only owner. A second driver of the same `state_dir` fails at once. The
  app-server of an earlier run whose driver died ends on its own once it sees its closed stdin; the run waits for it to
  exit (`previous_server_exit_seconds`, 60 by default), never signals it and never touches its thread locks. If it is
  still running then, or Codex reports that another app-server still holds the thread, the run starts nothing, writes
  no snapshot and fails as `busy:` (a failure to retry, not a state error). An app-server counts as exited only when
  that is known: it has no `/proc` entry, it is a zombie, or its pid now names another process. One whose identity
  cannot be read is still an owner (`busy:`, its record kept), an incomplete record is a state error and is kept, and
  a new app-server whose identity cannot be recorded is stopped before it is used.
- `version` prints the runtime identity, read from the installed files: the package's build record, the install
  record, the driver's own digest, the protocol and the checkpoint format.

Secrets never appear in the config or on the command line: the config names the environment variables that hold the
model key and the host's MCP token. The prompt is a file.

## Configuration

A JSON object; unknown keys and wrong types are refused.

| Key | Meaning |
| --- | --- |
| `protocol` | `1`. |
| `state_dir`, `workspace` | Absolute paths: where the session's state lives, and the task's workspace. |
| `model` | `name`, `reasoning_effort`, `base_url` (a Responses endpoint) and `api_key_env`. Every role uses this provider: the executor, the drafter, prober, reviewer and selector, and successors. |
| `system_prompt` | The executor's developer instructions, given to each new task. |
| `mcp` | The host's MCP endpoint (`url`, local HTTP only, and `bearer_token_env`), `tool_timeout_seconds`, the host's `submit_tools`, the `candidate_argument` of a submit tool that names the candidate directory (relative to the workspace), the host's `wait_tool`, and `authorized`. `authorized: true` is the host's grant for the lane to run with this server: the driver names it (`host`) in the lane's `authorized_mcp_servers`. Without it the lane abstains, as it does for any MCP server, which is reachable outside the isolated environment. Any other configured server makes it abstain either way. The grant is written into the lane's settings when the session is created and kept for every later task of the session. |
| `executor` | `uid`/`gid` of the executor, `check_uid`/`check_gid` of candidate checks, the executor's `home`, and the environment variables it may `pass_env`. The check user is dedicated: not root, and neither the driver's user nor the executor's. It is required when `task.check` is set. Without it no check is configured, and the check runner refuses to run one. |
| `task` | The task grant: `check` (a command run over each frozen candidate), `check_timeout_seconds`, `successor_sessions`, `task_seconds`, `repair_attempts`, `worker_deadline_seconds`. Written into the lane's settings when the session is created and kept for every later task of the session. |
| `shell_environment_exclude` | Variables the executor's commands never see. |
| `max_refused_deliveries` | How many refused deliveries one task may have before the run ends with the refusal. |
| `previous_server_exit_seconds` | How long a run waits for the app-server an earlier run left behind to exit (60). |

## Execution without Docker

`procodex` runs the executor and the checks in Docker containers it starts. A worker of a host such as Dune has no
Docker daemon, and is already isolated. The driver uses what the host gives instead:

- The executor environment is a local `codex exec-server`, started through `procodex_headless.py executor`, which
  keeps only the passed environment, drops to the executor user when the driver runs as root, and sets
  `no_new_privs`.
- The checks are host-managed. The lane's check environment says `execution: host_managed` and names
  `procodex_headless.py local-container` as its `docker`, and the check pipeline asks that runner only for what it gives:
  the check user with no new privileges, and read-only mounts. The runner accepts exactly the commands the pipeline issues
  (`image inspect`, `run` with read-only mounts, `rm -f`). It refuses any other, and any option it could not enforce,
  such as a network or capability option, rather than accept it unenforced. It runs a check only as the dedicated check
  user, and refuses a missing user, root, the driver's user or the executor's, before anything runs. It copies each
  read-only mount, leaves the copy owned by the driver's user and unwritable by group or others, so the check user can
  read it but not change it, and links it at its container path. It runs the pipeline as the check user with no new
  privileges and scratch directories that user owns. It runs one check at a time, and stops every process of the check
  user after each check, including one that left its process group.
- A host-managed check shares the worker's network, its filesystem as far as the check user's permissions allow, and its
  resource limits. It has no network isolation, no CPU or memory limit of its own, and no container image (the image
  identity it reports names this runtime). The container paths (`/candidate`, `/pc`, `/pc-base`, `/inputs/NAME`) are
  absolute paths of the host, which is why the runner needs root. The check receipts the reviewer reads open with this
  statement.
- CODEX_HOME, the ledger and the blobs belong to the driver's user. With a separate executor user, the executor and
  the checks can neither read nor write them.
- The workspace is an untrusted project in Codex's configuration, so a `.codex/config.toml` there, which the agent can
  write, never applies. Without that decision, Codex trusts a project when a thread starts in it with full access.

Progress publication (`progress` settings, `publish_progress`) pauses a Docker executor container, so it is not
offered in this mode. Review computations (`review_execution`) are off: the runner would refuse the container isolation
they ask for.

## Tasks, deliveries and rest

The host's MCP tools reach Codex through a local proxy with its own token. A call to one of the `submit_tools` is not
forwarded when the agent makes it. The driver records the request in its state and answers that the work is
delivered once ProContract has assessed it, so the agent ends its turn. A request whose candidate is not a directory
inside the workspace, or is under a path the capture policy leaves out, is refused at once (`delivery rejected`), so
the agent can fix it in the same turn. Each task's intake opens with the host's
delivery protocol: the request is the handoff, which the host records and acts on only after the assessment, and not
an obligation of the Contract. The lane journals the executor's own actions, not its calls to the host, so a request
made an obligation could never be seen met. The lane then captures, checks and reviews the handoff, and may repair.

When the lane rests, the request is a contract delivery only if the lane issued this task's Contract, proposed a
candidate after the request was made, and rested with an assessment of it: `supported`, `did_not_pass`, or
`not_verified` of an assessed class (`reviewer_unable`, `terms_gap`, `insufficient_evidence`, `budget_exhausted`,
`execution_constraint`). A rest that assessed nothing (`infrastructure`, which includes a responsibility the lane
could not recover, `execution_interrupted`, `no_handoff`) never carries an earlier assessment out. Otherwise the
request is withheld (`delivery withheld`) and the run fails.

What the lane runs on a handoff is its strategy's choice: the configured check only provides a command, and the
strategy may run it, diagnose, verify, or rest right after the capture, as `not_verified` / `insufficient_evidence`.
Such a handoff is still delivered, with that status. The forwarded delivery's `verified` is true only if the lane
recorded a verification event for that subject under the task's Contract; false claims nothing about checks or
diagnoses run outside one.

The driver then stops every process of the executor user except the exec-server, and captures the workspace again
with `pro-contract-store capture` under the task's admitted capture policy. If that subject differs from the one the
Contract's last Propose named, the work changed after the assessment: the request stays recorded (`delivery stale`),
and the agent gets another turn, after which the lane assesses the work again. If it is the same subject, the driver
writes it from that capture's store (`pro-contract-store materialize`) into a new directory,
`<workspace>/.procodex/deliveries/task<N>-request<M>`, owned by the driver's user and read-only to others, and
forwards the latest recorded request once with its candidate replaced by that copy's candidate directory. The host
reads the bytes ProContract assessed, whatever writes the workspace later: a background tool, or a file the capture
policy leaves out. A candidate directory that is not in the assessed subject is refused to the agent, under the same
Contract. The capture policy leaves `.procodex` out, so a copy is never part of a later subject; it stays in the
workspace, so a host that runs an open call again after a yield finds it, and an older copy is removed when the next
one is written. The delivery records the subject and the copy:

| Host answer | What the driver does |
| --- | --- |
| Done | `delivery accepted`; the run ends with `delivered`. |
| `still_running` with a job id | Calls the `wait_tool` on that job id until it is done. It never submits again. |
| Refused | `delivery refused`; a new turn under the same Contract carries the host's message. |
| Transport failure | `delivery failed`; the run ends with an error. The request is never sent again automatically. |

A request that was being forwarded when the run stopped is marked `handed_off` on resume. The host has its outcome,
and the driver never resends it.

Three facts stay apart: the run returned control (`result.reason`), a delivery reached the host (`delivery`), and a
Contract was settled. The driver never settles a Contract. Resting, finishing, process exit and an exhausted budget
are not Discharge. A delivery forwarded after the lane rests without Support carries that status (`contract`).

The capture policy excludes some paths (`.git`, `.venv`, `node_modules`, `target`, `__pycache__`, `.procodex`); files
there are not part of the assessed subject, and so not part of the delivered copy. A host that changes a delivered
candidate after accepting it (for example, setting a pinned field back) delivers something other than the assessed
subject for those changes; the delivery's `subject` says what was assessed.

## Output

stdout is protocol 1, one JSON object per line; stderr carries the app-server's diagnostics.

| `type` | Fields |
| --- | --- |
| `session` | `session_id`, `run` (this process), `task` (`index`, `key`, `thread_id`, `contract_id`), `new_task`, `runtime`, `boundary` (the controller, executor and check users), `model` |
| `turn` | `phase` (`started`, `completed`), `thread_id`, `turn_id`, `status`, `error` |
| `item` | `phase`, `thread_id`, `turn_id`, `item`: the app-server's thread item for the root thread |
| `usage` | `thread_id`, `role` (`executor`, `internal`), token counts and `responses` added since the thread was last counted |
| `contract` | `status`: the lane's status record, when it changes |
| `delivery` | `state` (`rejected`, `requested`, `stale`, `withheld`, `forwarding`, `pending`, `accepted`, `refused`, `failed`, `handed_off`), `id` and, by state, `tool`, `arguments`, `subject`, `verified`, `assessed`, `workspace`, `requested` and `path` (the requested candidate and the copy forwarded in its place), `job_id`, `message`, `contract` |
| `error` | `kind` (`provider`, `runtime`, `state`, `config`), `message`, `will_retry` |
| `snapshot` | `format`, `sha256`, `bytes`, `files`, `run`, `task` |
| `result` | `reason` (`delivered`, `rested`, `refused`, `abstained`, `terminated`, `error`), `failure`, `delivery`, `contract`, `usage_total`, `snapshot`, `run`, and when they apply `state_error`, `snapshot_error`, `delivery_refused`; always the last line |

The exit status is 0 for `delivered`, `rested` and `terminated` without a failure, and 1 otherwise. An abstention is
an error: a task that never received a Contract did not run under ProContract.

Usage comes from Codex's session logs, so it includes every internal role and successor. Each thread's counted totals
are kept in the session state, so a resumed session reports only what each thread added. `state_dir/usage.json`
holds the session's running total for a host that missed a line.

## Stopping and state

On SIGTERM the driver interrupts the active turn, which the lane records as an interruption without a handoff. It
then stops the app-server, which cancels the lane's background work and waits for its processes, and stops every
process of the executor and check users. After that it writes the snapshot. A later `resume` restores the
responsibility as the lane's recovery does: no interrupted paid action is replayed, and the next turn continues
the same Contract.

Once a run uses the live state, it removes any earlier snapshot. At its exit it writes `state_dir/snapshot.tar.gz`, a
gzip archive of CODEX_HOME and the driver's `driver.json`, without the regenerated `config.toml` and
`environments.toml` or the logs, and with a manifest of every file's SHA-256, the run's id, the current task's key,
the checkpoint format and the runtime identity. If that write fails, the run fails (`snapshot_error`) and no snapshot
is left: a host never restores an older state in place of this run's. A process killed before it wrote its snapshot
leaves none either. When CODEX_HOME is missing, `resume` imports the
snapshot. It first checks the archive's digest (`--expect-snapshot`), every file hash, the format, the protocol and the
source commit, and refuses on any difference. A refused snapshot is never replaced by a new session.

The lane admits a task in one transaction: its intake together with the task grant it authorizes. A process that
dies during the intake leaves all of it or none of it, so a retry continues an admitted task or admits it then; a
grant without its intake is never this thread's and blocks recovery. A Contract and its issued terms are committed
together as well. A task admitted but stopped before its Contract was issued (the lane was drafting it) resumes the
issuance when the next turn starts, drafting again from the original intake and base under the original grant; the
journal records each resumption. A drafter or prober whose worker turn was aborted, or that fails once the lane is
stopping, interrupted the issuance rather than deciding anything: the lane rests `not_verified / execution_interrupted`
with no Contract, which the driver ends as a failure to retry (never a withheld delivery), and the next session
resumes the issuance. Issue is applied once, so a task never has a second Contract.

The driver records the live app-server's process identity in `state_dir/app-server.json`, beside `driver.json` and
never in a snapshot, and removes it once that app-server has exited.

A task's grant stays the one it was admitted with: the lane keeps its budget, deadline and repair counts in its
ledger. A host that restarts the driver in a new process or on a new machine does not renew them. `task_seconds` is
wall-clock time from intake, so time the host spends with the task suspended counts against it.

## Tests

`scripts/test_procodex_headless.py` covers the driver's own mechanics without a native binary: the strict config,
snapshot integrity, compatibility and invalidation, task keys and first turns without a confirmation, the session's
one owner (another driver, an earlier run's app-server waited for and never signalled), an unadmitted intake sent
again only as it was first sent, usage counted
once across processes, the submit gate and the requests it refuses, which rests are deliverable, the forwarded copy,
the intake's delivery protocol and the check runner's argument checks. The native lane under the driver is covered by its host's integration tests against a built package.
