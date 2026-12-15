#!/usr/bin/env python3
"""Headless ProContract for a host that already isolates its workers.

One logical session holds a sequence of tasks. Each task is one Codex thread with native
ProContract: its first input is the intake, the lane issues the Contract, and the Contract
stays outstanding until a settler acts. The driver runs `codex app-server` and only adapts
transport; ProContract's own lane drafts, checks, reviews, repairs and hands off.

    procodex_headless.py run     --config CONFIG.json --task-key KEY --prompt-file PROMPT
    procodex_headless.py resume  --config CONFIG.json --session ID --task-key KEY --prompt-file PROMPT
                                 [--task-prompt-file PROMPT] [--expect-snapshot SHA256]
    procodex_headless.py version

`run` starts a new session and its first task. `resume` gives the task named by KEY one more turn
when it is the session's current task; otherwise it starts it as the next task, from the task
prompt, in a new thread and so under a new Contract. The key decides, so retrying after a start
that failed, or after a start whose confirmation was lost, lands on the same task and never
issues a second Contract for it. Secrets come from the environment, named by the config; prompts
come from files. stdout carries one JSON object per line (PROTOCOL); stderr carries diagnostics.

The driver keeps three facts apart. The run returned control (`result.reason`), a delivery
reached the host (`delivery` events), and a Contract was settled (never by this driver: no
Discharge is sent, and resting, finishing, an exit or an exhausted budget settle nothing).

Deliveries. The host's MCP tools reach Codex through a local proxy. A call to one of the
configured submit tools is not forwarded when the agent makes it: the driver records it, and
the agent is asked to end its turn so that ProContract assesses the work it hands off; a new
task's intake states this protocol, so the lane does not take the host's own later step for an
obligation of the work. When the lane rests with an assessment of a proposed candidate, the
executor's processes are stopped, the workspace is captured again by ProContract's store, and
the latest request is forwarded once only if that capture is the subject the lane assessed;
otherwise the request stays recorded and the agent gets another turn. A `still_running` answer
is followed with the wait tool on the same job id, never by submitting again; a refusal starts a
new turn under the same Contract with the host's message. No Contract, no proposed candidate or
a rest without an assessment withholds the request and fails the run.

Execution. The executor environment is a local `codex exec-server` started through the
`executor` subcommand, which drops to the configured executor user when the driver runs as
root. Candidate checks are host-managed (the lane's `execution: host_managed`): they run
through the `local-container` subcommand, a docker-compatible runner for exactly the commands
the check pipeline issues. A check runs only as a dedicated non-root check user, neither the
driver's nor the executor's (`executor.check_uid`, required when `task.check` is set; the
runner refuses any other). The runner copies each read-only mount, leaves the copy unwritable
by that user, places it at its container path by a link, and runs the pipeline as that user
with no new privileges, one check at a time, stopping every process of that user after each. A
check shares the worker's network, its filesystem as far as the check user's permissions allow,
and its resource limits; the container paths are absolute paths of the worker. The runner
refuses the isolation it cannot give (a network or capability option), rather than accept it
unenforced. The controller's state (CODEX_HOME, the ledger and blobs) stays readable only by
the driver's user.

State. Everything a task needs is under `state_dir`: CODEX_HOME and driver.json. Once a run
uses the live state it removes any earlier snapshot, and at its exit it writes its own
`snapshot.tar.gz`, a gzip archive with a manifest of file hashes, the run's id, the current
task's key and the runtime identity. A failed export fails the run and leaves no snapshot at
all, never an older one. A host that recreates the machine restores that one file; `resume`
imports it only after checking its digest, every file hash, the checkpoint format and the
runtime identity, and refuses otherwise. Model credentials, the MCP address and tokens are
written again by every run and never kept in the snapshot.

One owner. A run first holds the session alone: another driver of the same `state_dir` fails at
once, and the app-server of an earlier run whose driver died (it ends once it sees its closed
stdin) is waited for until it exits, for a bounded time, never signalled; its thread locks are
never touched. Until then the run starts nothing and writes nothing, and if the bound runs out
it fails `busy`, a failure a host retries, not a state error. An owner whose identity cannot be
read is never taken for one that has exited. A task that recorded its intake keeps it: a
continued task the lane never admitted, or one started again in a new thread, gets exactly that
intake, checked against the digest recorded before it was first sent.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import gzip
import hashlib
import http.client
import http.server
import io
import json
import os
import pwd
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path, PurePosixPath

PROTOCOL = 1            # the stdout event protocol and the config schema
CHECKPOINT_FORMAT = 1   # the snapshot layout and the driver.json schema
ENVIRONMENT_ID = "procodex-headless"
MCP_SERVER = "host"
PROXY_TOKEN_ENV = "PROCODEX_HEADLESS_MCP_TOKEN"
CANDIDATE_MOUNT = "/candidate"
CHECK_IMAGE = "procodex-headless-local"
# Never part of a snapshot: written again by every run, or scratch.
SNAPSHOT_SKIPPED = {"config.toml", "environments.toml", "log", "tmp", ".tmp"}
# Where a delivery's frozen copy of the assessed work is written, under the workspace. The capture policy leaves
# `.procodex` out, so a copy is never part of a later subject.
DELIVERY_DIR = PurePosixPath(".procodex/deliveries")
# The not_verified classes that are an assessment of the candidate a handoff froze. The others (infrastructure,
# including a responsibility the lane could not recover, an interrupted actor, no handoff) assess nothing.
ASSESSED_CLASSES = {"reviewer_unable", "terms_gap", "insufficient_evidence", "budget_exhausted", "execution_constraint"}
STATUS_POLL_SECONDS = 1.0
USAGE_POLL_SECONDS = 5.0
LANE_SILENT_SECONDS = 600.0
SHUTDOWN_TURN_SECONDS = 3.0
SHUTDOWN_SERVER_SECONDS = 6.0
# A session has one app-server at a time. Its identity is kept beside driver.json, never in a snapshot: a run whose
# driver died leaves an app-server that ends once its closed stdin is seen, and the next run waits this long for it.
SERVER_RECORD = "app-server.json"
DRIVER_LOCK = "driver.lock"
PREVIOUS_SERVER_SECONDS = 60
# Codex's answer when another app-server still holds a thread's writer lock.
ACTIVE_WRITER = re.compile(r"active writer", re.IGNORECASE)
USAGE_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
PR_SET_PDEATHSIG = 1
PR_SET_NO_NEW_PRIVS = 38
DEFAULT_PASS_ENV = ("PATH", "PYTHONPATH", "LANG", "LC_ALL", "TZ", "TERM",
                    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
# A provider's rate limit or outage, as the host may want to tell it from other failures.
TRANSIENT = re.compile(r"\b(?:429|500|502|503|504|529)\b|too many requests|rate[ _-]?limit|overloaded"
                       r"|service unavailable|stream disconnected|idle timeout", re.IGNORECASE)


class ConfigError(ValueError):
    pass


class StateError(RuntimeError):
    """The session's state is missing, damaged or from an incompatible runtime: never replaced silently."""


class IdentityUnknown(RuntimeError):
    """A process's identity cannot be established now (its /proc entry or the host's boot id cannot be read, or reads
    malformed). The process may still be running, so it is never taken for one that has exited."""


class Busy(RuntimeError):
    """Another process still owns the session's state (another driver, or the app-server of a run whose driver died):
    this run starts nothing and changes nothing, and a later run may find it free. Not a state error."""


# --- configuration -------------------------------------------------------------------------

CONFIG_KEYS = {
    "protocol": int, "state_dir": str, "workspace": str, "model": dict, "system_prompt": str, "mcp": dict,
    "executor": dict, "task": dict, "shell_environment_exclude": list, "max_refused_deliveries": int,
    "previous_server_exit_seconds": int,
}
MODEL_KEYS = {"name": str, "reasoning_effort": (str, type(None)), "base_url": str, "api_key_env": str}
MCP_KEYS = {"url": str, "bearer_token_env": str, "tool_timeout_seconds": int, "submit_tools": list,
            "candidate_argument": str, "wait_tool": str, "authorized": bool}
EXECUTOR_KEYS = {"uid": (int, type(None)), "gid": (int, type(None)), "check_uid": (int, type(None)),
                 "check_gid": (int, type(None)), "home": str, "pass_env": list}
TASK_KEYS = {"check": (str, type(None)), "check_timeout_seconds": int, "successor_sessions": (int, type(None)),
             "task_seconds": (int, type(None)), "repair_attempts": int, "worker_deadline_seconds": int}
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}


def _strict(section: str, value, keys: dict, required: set) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{section} must be an object")
    unknown = set(value) - set(keys)
    if unknown:
        raise ConfigError(f"{section}: unknown keys {sorted(unknown)}")
    missing = required - set(value)
    if missing:
        raise ConfigError(f"{section}: missing keys {sorted(missing)}")
    for key, kind in keys.items():
        if key in value and (not isinstance(value[key], kind) or isinstance(value[key], bool) and kind is int):
            raise ConfigError(f"{section}.{key} has the wrong type")
    return value


def load_config(path: Path) -> dict:
    config = _strict("config", json.loads(Path(path).read_text(encoding="utf-8")), CONFIG_KEYS,
                     {"protocol", "state_dir", "workspace", "model", "mcp", "executor", "task"})
    if config["protocol"] != PROTOCOL:
        raise ConfigError(f"config protocol {config['protocol']} is not {PROTOCOL}")
    model = _strict("model", config["model"], MODEL_KEYS, {"name", "base_url", "api_key_env"})
    if model.get("reasoning_effort") not in (None, *EFFORTS):
        raise ConfigError(f"model.reasoning_effort {model['reasoning_effort']!r} is not one of {sorted(EFFORTS)}")
    mcp = _strict("mcp", config["mcp"], MCP_KEYS, {"url", "bearer_token_env", "tool_timeout_seconds",
                                                  "submit_tools", "candidate_argument", "wait_tool"})
    if not all(isinstance(name, str) and name for name in mcp["submit_tools"]):
        raise ConfigError("mcp.submit_tools must name tools")
    executor = _strict("executor", config["executor"], EXECUTOR_KEYS, {"home"})
    if (executor.get("uid") is None) != (executor.get("gid") is None):
        raise ConfigError("executor.uid and executor.gid go together")
    if (executor.get("check_uid") is None) != (executor.get("check_gid") is None):
        raise ConfigError("executor.check_uid and executor.check_gid go together")
    if executor.get("check_uid") is not None:
        try:
            dedicated_check_user((executor["check_uid"], executor["check_gid"]), executor.get("uid"))
        except ValueError as error:
            raise ConfigError(f"executor.check_uid: {error}") from error
    task = _strict("task", config["task"], TASK_KEYS, set())
    if task.get("check") is not None and executor.get("check_uid") is None:
        raise ConfigError("task.check runs host-managed checks, which need a dedicated non-root check user: set "
                          "executor.check_uid and executor.check_gid")
    for key in ("check_timeout_seconds", "repair_attempts", "worker_deadline_seconds"):
        if key in task and task[key] < (0 if key == "repair_attempts" else 1):
            raise ConfigError(f"task.{key} is out of range")
    if task.get("successor_sessions") is not None and task["successor_sessions"] < 0:
        raise ConfigError("task.successor_sessions must not be negative")
    if task.get("task_seconds") is not None and task["task_seconds"] < 1:
        raise ConfigError("task.task_seconds must be positive")
    if config.get("previous_server_exit_seconds", PREVIOUS_SERVER_SECONDS) < 1:
        raise ConfigError("previous_server_exit_seconds must be positive")
    for path_key in ("state_dir", "workspace"):
        if not Path(config[path_key]).is_absolute():
            raise ConfigError(f"{path_key} must be absolute")
    if not all(isinstance(name, str) for name in config.get("shell_environment_exclude", [])):
        raise ConfigError("shell_environment_exclude must name variables")
    return config


# --- runtime identity ----------------------------------------------------------------------

def runtime_root() -> Path:
    # installed as <root>/libexec/procodex_headless.py beside <root>/package
    return Path(os.environ.get("PROCODEX_HEADLESS_ROOT") or Path(__file__).resolve().parent.parent)


def file_digest(path: Path) -> str:
    with open(path, "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def runtime_identity(root: Path | None = None) -> dict:
    """What actually runs, read from the installed files: the package's build record, the
    install record (repository, upstream revision, patches) and this driver's own bytes."""
    root = root or runtime_root()
    build = json.loads((root / "package" / "build-source.json").read_text())
    install = root / "runtime.json"
    return {
        "source_commit": build["source_commit"],
        "version": build["version"],
        "target": build["target"],
        "profile": build["profile"],
        "codex_sha256": build["binaries"]["codex"],
        "install": json.loads(install.read_text()) if install.is_file() else None,
        "driver_sha256": file_digest(Path(__file__).resolve()),
        "protocol": PROTOCOL,
        "checkpoint_format": CHECKPOINT_FORMAT,
    }


def compatible(saved: dict, current: dict) -> str | None:
    """Why a saved session cannot continue on this runtime, or None. Cross-version restore
    needs an explicit migration, which this release does not have."""
    for key in ("checkpoint_format", "protocol", "source_commit"):
        if saved.get(key) != current.get(key):
            return f"{key} {saved.get(key)!r} differs from this runtime's {current.get(key)!r}"
    return None


# --- output --------------------------------------------------------------------------------

class Emitter:
    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self.lock = threading.Lock()

    def __call__(self, event: str, /, **fields) -> None:
        line = json.dumps({"type": event, **fields}, ensure_ascii=False, default=str)
        with self.lock:
            self.stream.write(line + "\n")
            self.stream.flush()


def diagnose(message: str) -> None:
    print(f"procodex-headless: {message}", file=sys.stderr, flush=True)


# --- files ---------------------------------------------------------------------------------

def atomic_write(path: Path, data: bytes | str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(temporary, "wb") as output:
        output.write(data.encode() if isinstance(data, str) else data)
        output.flush()
        os.fsync(output.fileno())
    os.chmod(temporary, mode)
    os.replace(temporary, path)


class Inline(dict):
    """A mapping written as a TOML inline table rather than as a table of its own."""


def toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {toml_value(v)}" for k, v in value.items()) + " }"
    raise TypeError(f"no TOML form for {type(value).__name__}")


def toml(document: dict, prefix: tuple = ()) -> str:
    def table(value) -> bool:
        return isinstance(value, dict) and not isinstance(value, Inline)

    lines = [f"{json.dumps(k)} = {toml_value(v)}" for k, v in document.items() if v is not None and not table(v)]
    for key, value in document.items():
        if table(value):
            names = (*prefix, key)
            lines += ["", "[" + ".".join(json.dumps(name) for name in names) + "]", toml(value, names).rstrip("\n")]
    return "\n".join(lines) + "\n"


# --- one owner of a session ----------------------------------------------------------------

BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


def process_identity(pid: int) -> dict | None:
    """A running process by its pid, start time and the host's boot. None only once it is known to have exited: it has
    no /proc entry, or it is a zombie, which has closed its files and with them its locks. IdentityUnknown when that
    cannot be established; a process whose identity is unknown may still be running. The start time tells a recorded
    process from a later one with its pid."""
    try:
        stat_line = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as error:
        raise IdentityUnknown(f"/proc/{pid}/stat cannot be read: {error}") from error
    try:
        fields = stat_line[stat_line.rindex(")") + 2:].split()
        state, start = fields[0], fields[19]
    except (ValueError, IndexError) as error:
        raise IdentityUnknown(f"/proc/{pid}/stat is malformed") from error
    if state in ("Z", "X"):
        return None
    try:
        boot = BOOT_ID.read_text().strip()
    except OSError as error:
        raise IdentityUnknown(f"the host's boot id cannot be read: {error}") from error
    if not start.isdigit() or not boot:
        raise IdentityUnknown(f"process {pid} has no usable start time or boot id")
    return {"pid": pid, "start": start, "boot": boot}


def recorded_identity(value) -> dict:
    """A recorded app-server identity, complete: pid, start time and boot id, and nothing else. Anything less names no
    process for certain; the record is kept, and nothing is taken over on its account."""
    if (isinstance(value, dict) and set(value) == {"pid", "start", "boot"} and type(value["pid"]) is int
            and value["pid"] > 0 and isinstance(value["start"], str) and value["start"].isdigit()
            and isinstance(value["boot"], str) and value["boot"]):
        return value
    raise StateError(f"{SERVER_RECORD} is not a complete process identity; it is kept, and no app-server is started")


def has_exited(identity: dict) -> bool:
    """Whether the process `identity` names is known to have exited: gone, or its pid now names another process. An
    identity that cannot be read is not an exit."""
    try:
        return process_identity(identity["pid"]) != identity
    except IdentityUnknown:
        return False


def wait_for_exit(identity: dict, seconds: float) -> bool:
    """Whether the process `identity` names is known to have exited, waiting at most `seconds`: woken by its exit
    through a pidfd, or, where the kernel has none, by its /proc entry. It is never signalled."""
    deadline = time.monotonic() + seconds
    try:
        descriptor = os.pidfd_open(identity["pid"])
    except ProcessLookupError:
        return True
    except (AttributeError, OSError):
        descriptor = None
    try:
        # the pidfd names whatever had the pid when it was opened: the recorded process only if it matches then
        if has_exited(identity):
            return True
        if descriptor is not None:
            poller = select.poll()
            poller.register(descriptor, select.POLLIN)
            while (remaining := deadline - time.monotonic()) > 0:
                if poller.poll(int(remaining * 1000) + 1):
                    if has_exited(identity):
                        return True
                    break   # not confirmed: the /proc entry decides, until the deadline
        while time.monotonic() < deadline:
            time.sleep(0.05)
            if has_exited(identity):
                return True
        return False
    finally:
        if descriptor is not None:
            os.close(descriptor)


# --- the session state ---------------------------------------------------------------------

class Session:
    """state_dir/codex-home is CODEX_HOME; state_dir/driver.json is the driver's own record."""

    def __init__(self, config: dict, identity: dict):
        self.config, self.identity = config, identity
        # this process: its snapshot names it, so a host can tell this run's snapshot from an older one
        self.run_id = uuid.uuid4().hex[:16]
        self.dir = Path(config["state_dir"])
        self.home = self.dir / "codex-home"
        self.meta_path = self.dir / "driver.json"
        self.snapshot_path = self.dir / "snapshot.tar.gz"
        self.meta: dict = {}
        self.live = False   # this run uses the live state: only then does its exit write a snapshot
        self.lock_file = None

    @property
    def task(self) -> dict:
        return self.meta["tasks"][-1]

    # --- its owner

    def acquire(self, previous_server_seconds: float, emit: Emitter) -> None:
        """Make this run the session's only owner before anything reads or writes its state: no other driver holds
        it, and the app-server of an earlier run whose driver died (it ends once it sees its closed stdin) has
        exited. That app-server is waited for at most `previous_server_seconds`, never signalled, and its thread
        locks are never touched: still running then, the run is Busy and starts nothing."""
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock_file = open(self.dir / DRIVER_LOCK, "a")   # not inherited: the app-server never holds it
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy("another driver holds this session") from error
        path = self.dir / SERVER_RECORD
        try:
            recorded = json.loads(path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            raise StateError(f"{SERVER_RECORD} cannot be read: {error}") from error
        recorded = recorded_identity(recorded)
        try:
            current = process_identity(recorded["pid"])
        except IdentityUnknown as error:
            raise Busy(f"the session's previous app-server (pid {recorded['pid']}) cannot be identified now ({error}); "
                       "its record is kept and no second app-server was started") from error
        if current == recorded:
            emit("notice", message=f"the session's previous app-server (pid {recorded['pid']}) is still running; "
                                   f"waiting up to {previous_server_seconds} s for it to exit")
            if not wait_for_exit(recorded, previous_server_seconds):
                raise Busy(f"the session's previous app-server (pid {recorded['pid']}) was not seen to exit in "
                           f"{previous_server_seconds} s; no second app-server was started")
        # it exited, or its pid now names another process
        path.unlink(missing_ok=True)

    def record_server(self, pid: int) -> None:
        """Records the app-server this run started, or raises: an app-server whose identity is not recorded could
        outlive this run unseen by the next."""
        identity = process_identity(pid)
        if identity is None:
            raise IdentityUnknown(f"the app-server (pid {pid}) exited before its identity was recorded")
        atomic_write(self.dir / SERVER_RECORD, json.dumps(identity))

    def forget_server(self) -> None:
        (self.dir / SERVER_RECORD).unlink(missing_ok=True)

    def save(self) -> None:
        atomic_write(self.meta_path, json.dumps(self.meta, indent=1, sort_keys=True))

    def create(self, emit: Emitter) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.dir, 0o700)
        if self.home.exists() or self.meta_path.exists():
            # an explicit new session never reuses or deletes an earlier one
            aside = self.dir / f"replaced-{time.strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(2)}"
            aside.mkdir(mode=0o700)
            for name in ("codex-home", "driver.json", "snapshot.tar.gz", "snapshot.json"):
                if (self.dir / name).exists():
                    os.replace(self.dir / name, aside / name)
            emit("notice", message=f"an earlier session's state was moved aside to {aside.name}")
        self.home.mkdir(mode=0o700)
        self.meta = {"format": CHECKPOINT_FORMAT, "session_id": f"pcx-{uuid.uuid4().hex}",
                     "runtime": self.identity, "created_at": time.time(), "tasks": [],
                     "usage": {"threads": {}, "total": dict.fromkeys(USAGE_KEYS, 0)}}
        self.save()

    def open(self, session_id: str, expect_snapshot: str | None) -> None:
        if not self.home.is_dir():
            self.import_snapshot(expect_snapshot)
        if not self.meta_path.is_file():
            raise StateError("session state has no driver.json")
        self.meta = json.loads(self.meta_path.read_text())
        if self.meta.get("format") != CHECKPOINT_FORMAT:
            raise StateError(f"driver.json format {self.meta.get('format')!r} is not {CHECKPOINT_FORMAT}")
        if self.meta.get("session_id") != session_id:
            raise StateError(f"the state holds session {self.meta.get('session_id')!r}, not {session_id!r}")
        reason = compatible(self.meta.get("runtime") or {}, self.identity)
        if reason:
            raise StateError(f"the session cannot continue on this runtime: {reason}")
        if not self.meta.get("tasks"):
            raise StateError("the session has no task to continue")

    def task_action(self, key: str, can_create: bool) -> str:
        """`continue` the current task when it has this key and its first turn took effect; `restart` it
        when it was recorded but its first turn provably did not (Codex keeps no thread before its first
        turn, and no intake means no Contract); `create` the next task otherwise. The key and this
        record decide, not the caller's memory of an earlier attempt, so a retry after a failed start or
        a lost confirmation lands on the same task. Any other state is refused.

        A first turn is marked sent before it is requested and started once the app-server confirms it.
        A sent turn without a confirmation took effect if the lane recorded its intake, its Contract has
        events, or Codex kept the thread's rollout: the task continues, and a thread that then cannot be
        resumed fails the run. Only without any of these does it start again in a new thread."""
        tasks = self.meta.get("tasks") or []
        if tasks and tasks[-1].get("key") == key:
            task = tasks[-1]
            if task.get("intake"):
                return "continue"
            evidence = self.first_turn_evidence(task["thread_id"]) if task.get("intake_sent") else None
            if evidence:
                task["intake"], task["intake_recovered"] = task["intake_sent"], evidence
                self.save()
                return "continue"
            if not can_create:
                raise StateError(f"task {key!r} never started and there is no task prompt to start it with")
            return "restart"
        if any(task.get("key") == key for task in tasks):
            raise StateError(f"task {key!r} is not the session's current task")
        if not can_create:
            raise StateError(f"the session has no task {key!r} and no task prompt to start it with")
        return "create"

    def ledger_rows(self, sql: str, args: tuple = ()) -> list:
        """Rows of the lane's ledger, read only. No ledger, or a table the lane has not made yet, is no
        rows; any other failure is a state error, never taken for an absence."""
        ledger = self.home / "pro_contract" / "ledger_1.sqlite"
        if not ledger.is_file():
            return []
        try:
            with contextlib.closing(sqlite3.connect(f"file:{ledger}?mode=ro", uri=True, timeout=5)) as db:
                return db.execute(sql, args).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error):
                return []
            raise StateError(f"the ledger cannot be read: {error}") from error

    def first_turn_evidence(self, thread_id: str) -> str | None:
        """What shows that a thread's first turn took effect, or None."""
        if self.ledger_rows("SELECT 1 FROM experiment_events WHERE kind = 'intake' "
                            "AND json_extract(event_json, '$.body.thread_id') = ? LIMIT 1", (thread_id,)):
            return "ProContract recorded its intake"
        if self.ledger_rows("SELECT 1 FROM events WHERE contract_id = ? LIMIT 1", (f"{thread_id}.1",)):
            return "its Contract has events"
        if any((self.home / "sessions").glob(f"**/rollout-*-{thread_id}.jsonl")):
            return "Codex kept its rollout"
        return None

    def ledger_seq(self) -> int:
        """The ledger's last event: a Propose after it is later than now."""
        rows = self.ledger_rows("SELECT COALESCE(MAX(seq), 0) FROM events")
        return int(rows[0][0]) if rows else 0

    def capture_policy(self) -> tuple[str, list[str]]:
        """The workspace root and the excluded paths the task was admitted with (this config's, before
        the lane's settings exist)."""
        path = self.home / "pro_contract" / "settings.json"
        settings = json.loads(path.read_text()) if path.is_file() else contract_settings(self.config)
        return settings["evaluation"]["workspace_host_root"], list(settings["evaluation"]["excluded_paths"])

    def invalidate_snapshot(self) -> None:
        """Once the live state is in use, an earlier snapshot no longer describes it: removed, so that
        only this run's own snapshot, written at its exit, can restore the session."""
        self.live = True
        for name in ("snapshot.tar.gz", "snapshot.json"):
            path = self.dir / name
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

    # --- snapshots

    def snapshot_files(self) -> list[tuple[str, Path]]:
        files = [("driver.json", self.meta_path)]
        for directory, folders, names in os.walk(self.home):
            relative = Path(directory).relative_to(self.home)
            if relative == Path("."):
                folders[:] = [name for name in folders if name not in SNAPSHOT_SKIPPED]
                names = [name for name in names if name not in SNAPSHOT_SKIPPED]
            for name in sorted(names):
                path = Path(directory) / name
                if path.is_file() and not path.is_symlink():
                    files.append(((Path("codex-home") / relative / name).as_posix(), path))
            folders.sort()
        return files

    def export_snapshot(self) -> dict:
        files = self.snapshot_files()
        manifest = {"format": CHECKPOINT_FORMAT, "session_id": self.meta.get("session_id"), "run": self.run_id,
                    "task": (self.meta.get("tasks") or [{}])[-1].get("key"),
                    "runtime": self.identity, "files": {name: file_digest(path) for name, path in files}}
        temporary = self.snapshot_path.with_name(f".{self.snapshot_path.name}.{os.getpid()}.tmp")
        with open(temporary, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=3, mtime=0) as zipped, \
                tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
            data = json.dumps(manifest, indent=1, sort_keys=True).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(data), 0o600
            archive.addfile(info, io.BytesIO(data))
            for name, path in files:
                info = tarfile.TarInfo(f"state/{name}")
                info.size, info.mode, info.mtime = path.stat().st_size, 0o600, int(path.stat().st_mtime)
                with open(path, "rb") as source:
                    archive.addfile(info, source)
        os.chmod(temporary, 0o600)
        os.replace(temporary, self.snapshot_path)
        digest = file_digest(self.snapshot_path)
        record = {"format": CHECKPOINT_FORMAT, "sha256": digest, "bytes": self.snapshot_path.stat().st_size,
                  "files": len(files), "session_id": self.meta.get("session_id"), "run": self.run_id,
                  "task": manifest["task"]}
        atomic_write(self.dir / "snapshot.json", json.dumps(record, indent=1))
        return record

    def import_snapshot(self, expect: str | None) -> None:
        if not self.snapshot_path.is_file():
            raise StateError("no session state and no snapshot to restore it from")
        digest = file_digest(self.snapshot_path)
        if expect is not None and digest != expect:
            raise StateError(f"snapshot digest {digest} is not the expected {expect}")
        staging = Path(tempfile.mkdtemp(prefix=".import-", dir=self.dir))
        try:
            with tarfile.open(self.snapshot_path, mode="r:gz") as archive:
                members = archive.getmembers()
                if not members or members[0].name != "manifest.json":
                    raise StateError("snapshot has no manifest")
                manifest = json.loads(archive.extractfile(members[0]).read())
                if manifest.get("format") != CHECKPOINT_FORMAT:
                    raise StateError(f"snapshot format {manifest.get('format')!r} is not {CHECKPOINT_FORMAT}")
                reason = compatible(manifest.get("runtime") or {}, self.identity)
                if reason:
                    raise StateError(f"the snapshot cannot be restored on this runtime: {reason}")
                expected = manifest.get("files") or {}
                seen = {}
                for member in members[1:]:
                    name = member.name.removeprefix("state/")
                    parts = Path(name).parts
                    if (not member.name.startswith("state/") or not member.isfile() or Path(name).is_absolute()
                            or ".." in parts or name not in expected):
                        raise StateError(f"snapshot member {member.name!r} is not part of its manifest")
                    target = staging / name
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with archive.extractfile(member) as source, open(target, "wb") as output:
                        shutil.copyfileobj(source, output)
                    os.chmod(target, 0o600)
                    seen[name] = file_digest(target)
                if seen != expected:
                    raise StateError("snapshot files differ from their manifest")
        except (tarfile.TarError, OSError, EOFError, ValueError) as error:
            shutil.rmtree(staging, ignore_errors=True)
            raise StateError(f"snapshot cannot be read: {error}") from error
        except StateError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        (staging / "codex-home").mkdir(exist_ok=True, mode=0o700)
        os.replace(staging / "codex-home", self.home)
        os.replace(staging / "driver.json", self.meta_path)
        shutil.rmtree(staging, ignore_errors=True)


# --- codex home ----------------------------------------------------------------------------

def codex_config(config: dict, proxy_url: str) -> str:
    model, mcp = config["model"], config["mcp"]
    excluded = [*config.get("shell_environment_exclude", []), PROXY_TOKEN_ENV, "CODEX_HOME"]
    document = {
        "model": model["name"],
        "model_provider": "host",
        "model_reasoning_effort": model.get("reasoning_effort"),
        "approval_policy": "never",
        # the executor environment is the host's isolated worker; Codex adds no sandbox inside it
        "sandbox_mode": "danger-full-access",
        "web_search": "disabled",
        "check_for_update_on_startup": False,
        "cli_auth_credentials_store": "file",
        "sqlite_home": str(Path(config["state_dir"]) / "codex-home"),
        "log_dir": str(Path(config["state_dir"]) / "codex-home" / "log"),
        "analytics": {"enabled": False},
        "feedback": {"enabled": False},
        "otel": {"exporter": "none", "trace_exporter": "none", "metrics_exporter": "none"},
        # no subagents (agents.enabled), hooks, apps or plugins; [features].multi_agent is deprecated in favour of
        # agents.enabled and is left unset
        "features": {"pro_contract": True, "hooks": False, "apps": False, "plugins": False, "multi_agent_v2": False},
        "agents": {"enabled": False},
        "shell_environment_policy": {
            "inherit": "all",
            "set": Inline({"HOME": config["executor"]["home"]}),
            "filters": Inline({name: "exclude" for name in excluded}),
        },
        "model_providers": {"host": {"name": "Host model proxy", "base_url": model["base_url"],
                                     "wire_api": "responses", "env_key": model["api_key_env"]}},
        "mcp_servers": {MCP_SERVER: {"url": proxy_url, "bearer_token_env_var": PROXY_TOKEN_ENV,
                                     "tool_timeout_sec": mcp["tool_timeout_seconds"],
                                     "startup_timeout_sec": 60, "required": True}},
        # the workspace is an untrusted project, so a .codex/config.toml the agent writes there never applies. Without
        # a decision, Codex trusts a project when a thread starts there with full access, and its config would then
        # add or redirect MCP servers, hooks and every other setting for the threads that follow
        "projects": {config["workspace"]: {"trust_level": "untrusted"}},
    }
    return toml(document)


def environments_config(config: dict, config_path: Path) -> str:
    # isolated (-I): it starts as the driver's user, and PYTHONPATH may name directories the executor writes
    program = sys.executable
    args = ["-I", str(Path(__file__).resolve()), "executor", "--config", str(config_path)]
    return (f'default = "{ENVIRONMENT_ID}"\ninclude_local = false\n\n[[environments]]\n'
            f'id = "{ENVIRONMENT_ID}"\nprogram = {json.dumps(program)}\nargs = {json.dumps(args)}\n')


def contract_settings(config: dict) -> dict:
    task, executor = config["task"], config["executor"]
    # never the driver's own identity: without a check user no check is configured, and the runner refuses one
    check_user = f"{executor['check_uid']}:{executor['check_gid']}" if executor.get("check_uid") is not None else ""
    settings = {
        "evaluation": {
            "environment_id": ENVIRONMENT_ID,
            "workspace_container_root": config["workspace"],
            "workspace_host_root": config["workspace"],
            "excluded_paths": [".git", ".venv", "node_modules", "target", "__pycache__", ".procodex"],
            "check": {
                # no Docker here: the checks run through this driver's own runner, and ask it only for the isolation
                # it gives (procodex-local-container)
                "execution": "host_managed",
                "docker": str(runtime_root() / "libexec" / "procodex-local-container"),
                "image": CHECK_IMAGE,
                "user": check_user,
                "candidate_mount": CANDIDATE_MOUNT,
                "timeout_secs": task.get("check_timeout_seconds", 300),
                "build_command": task.get("check"),
                "candidate_command": None,
            },
            "reference_command": None,
        },
        "repair_attempts": task.get("repair_attempts", 1),
        # the host's own decision, never the agent's: the lane runs with the one MCP server this driver configures
        # (its proxy to the host's tools) only when the host's config authorizes it; any other server still makes
        # the lane abstain
        **({"authorized_mcp_servers": [MCP_SERVER]} if config["mcp"].get("authorized") else {}),
        "worker": {"model": None, "reasoning_effort": None,
                   "deadline_secs": task.get("worker_deadline_seconds", 900)},
        # a successor never issues a new contract or grant; None means no explicit ceiling
        "succession": {"total_secs": task.get("task_seconds"),
                       **({"max_sessions": task["successor_sessions"]}
                          if task.get("successor_sessions") is not None else {})},
    }
    return settings


def prepare_home(session: Session, config: dict, config_path: Path, proxy_url: str, emit: Emitter) -> None:
    home = session.home
    atomic_write(home / "config.toml", codex_config(config, proxy_url))
    atomic_write(home / "environments.toml", environments_config(config, config_path))
    settings_path = home / "pro_contract" / "settings.json"
    wanted = contract_settings(config)
    if settings_path.is_file():
        # a continued task keeps the grant it was admitted with
        if json.loads(settings_path.read_text()) != wanted:
            emit("notice", message="contract settings differ from this config; the admitted grant is kept")
    else:
        atomic_write(settings_path, json.dumps(wanted, indent=2) + "\n")


# --- users and processes -------------------------------------------------------------------

def libc():
    return ctypes.CDLL(None, use_errno=True)


def set_parent_death_signal() -> None:
    if sys.platform.startswith("linux"):
        libc().prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)


def drop_to(uid: int, gid: int) -> None:
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)


def ensure_user(name: str, uid: int, gid: int, home: str) -> None:
    """A passwd and group entry, for tools that look their user up; root only."""
    if os.geteuid() != 0:
        return
    for path, line in ((Path("/etc/passwd"), f"{name}:x:{uid}:{gid}::{home}:/bin/sh"),
                       (Path("/etc/group"), f"{name}:x:{gid}:")):
        text = path.read_text() if path.exists() else ""
        ids = {entry.split(":")[2] for entry in text.splitlines() if entry.count(":") >= 2}
        if str(uid if path.name == "passwd" else gid) not in ids:
            path.write_text(text + ("" if not text or text.endswith("\n") else "\n") + line + "\n")


def give(root: Path, uid: int, gid: int) -> None:
    """root and everything under it to uid:gid, by directory descriptor, never through a link."""
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.chown(root_fd, uid, gid)
    finally:
        os.close(root_fd)
    for _, directories, files, parent in os.fwalk(root, follow_symlinks=False):
        for name in [*directories, *files]:
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or info.st_uid == uid or (not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1):
                continue
            os.chown(name, uid, gid, dir_fd=parent, follow_symlinks=False)


def user_processes(uid: int, proc: Path = Path("/proc"), keep_parent: int | None = None) -> list[int]:
    """The pids whose real uid is uid, except the direct children of keep_parent."""
    found = []
    for entry in proc.iterdir() if proc.is_dir() else []:
        if not entry.name.isdigit():
            continue
        try:
            status = (entry / "status").read_text()
        except OSError:
            continue
        fields = {line.split(":", 1)[0]: line.split(":", 1)[1].split() for line in status.splitlines() if ":" in line}
        uids, parent = fields.get("Uid") or [], (fields.get("PPid") or ["0"])[0]
        if uids and int(uids[0]) == uid and not (keep_parent is not None and int(parent) == keep_parent):
            found.append(int(entry.name))
    return found


def stop_user(uid: int | None, gid: int | None, keep_parent: int | None = None) -> None:
    """Every process of uid, including those that left our process groups, except the direct
    children of keep_parent (the app-server's exec-server). A container without CAP_KILL lets root
    signal another user's process only through a process of that user."""
    if uid is None or uid == os.getuid() or not sys.platform.startswith("linux"):
        return
    for _ in range(50):
        victims = user_processes(uid, keep_parent=keep_parent)
        if not victims:
            return
        child = os.fork()
        if child == 0:
            try:
                drop_to(uid, gid)
                for pid in victims:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL)
            finally:
                os._exit(0)
        os.waitpid(child, 0)
        time.sleep(0.02)
    raise RuntimeError(f"processes of uid {uid} outlived 50 rounds of SIGKILL: {user_processes(uid)}")


# --- the executor environment --------------------------------------------------------------

def command_executor(config_path: Path) -> int:
    """environments.toml starts this: a local exec-server as the executor user, with only the
    passed environment, and no way back to more privileges."""
    config = load_config(config_path)
    executor = config["executor"]
    keep = executor.get("pass_env") or list(DEFAULT_PASS_ENV)
    environment = {name: os.environ[name] for name in keep if name in os.environ}
    environment["HOME"] = executor["home"]
    codex = runtime_root() / "package" / "bin" / "codex"
    argv = [str(codex), "exec-server", "--listen", "stdio", "--max-process-output-bytes", "33554432",
            "--max-total-output-bytes", "268435456", "--max-process-seconds", "1800"]
    if executor.get("uid") is not None and os.geteuid() == 0:
        drop_to(executor["uid"], executor["gid"])
    if sys.platform.startswith("linux"):
        set_parent_death_signal()
        libc().prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
    os.chdir(config["workspace"])
    os.execve(argv[0], argv, environment)
    return 127


# --- the local check runner ----------------------------------------------------------------

def parse_run(args: list[str]) -> dict:
    """The subset of `docker run` the check pipeline issues for a host-managed check; anything else is refused."""
    run = {"name": None, "user": None, "mounts": [], "entrypoint": None, "image": None, "command": []}
    index = 0
    while index < len(args):
        flag = args[index]
        value = args[index + 1] if index + 1 < len(args) else None
        if flag == "--rm":
            index += 1
            continue
        if flag in ("--name", "--network", "--cap-drop", "--security-opt", "--user", "-v", "--mount", "--entrypoint"):
            if value is None:
                raise ValueError(f"{flag} needs a value")
            if flag == "--name":
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,200}", value):
                    raise ValueError("invalid container name")
                run["name"] = value
            elif flag == "--network":
                # the isolation this runner cannot give is refused, never accepted unenforced
                raise ValueError(f"--network {value} is not supported: a host-managed check shares the worker's "
                                 "network")
            elif flag == "--cap-drop":
                raise ValueError(f"--cap-drop {value} is not supported: a host-managed check runs as the check user "
                                 "with no new privileges")
            elif flag == "--security-opt" and value != "no-new-privileges":
                raise ValueError(f"unsupported security option {value!r}")
            elif flag == "--user":
                if not value:
                    dedicated_check_user(None)
                user, _, group = value.partition(":")
                if not (user.isdigit() and group.isdigit()):
                    raise ValueError("--user must be uid:gid")
                run["user"] = (int(user), int(group))
            elif flag == "-v":
                parts = value.split(":")
                if len(parts) != 3 or parts[2] != "ro":
                    raise ValueError("only read-only volume mounts are supported")
                run["mounts"].append((parts[0], parts[1]))
            elif flag == "--mount":
                fields = dict(part.partition("=")[::2] for part in value.split(","))
                if fields.get("type") != "bind" or "readonly" not in value.split(","):
                    raise ValueError("only read-only bind mounts are supported")
                run["mounts"].append((fields["src"], fields["dst"]))
            elif flag == "--entrypoint":
                run["entrypoint"] = value
            index += 2
            continue
        if flag.startswith("-"):
            raise ValueError(f"unsupported option {flag}")
        run["image"], run["command"] = flag, args[index + 1:]
        break
    if run["name"] is None or run["image"] is None or run["entrypoint"] is None:
        raise ValueError("a run needs --name, --entrypoint and an image")
    for source, target in run["mounts"]:
        if not (Path(source).is_absolute() and Path(target).is_absolute()) or ".." in Path(target).parts \
                or target in ("/", "/tmp", "/proc", "/dev", "/sys", "/etc", "/usr", "/bin", "/lib"):
            raise ValueError(f"unsupported mount {source}:{target}")
    return run


RUN_ROOT = Path("/tmp/procodex-local-container")
SCRIPT_SCRATCH = ("/tmp/pc-work", "/tmp/pc-home", "/tmp/pc-diff")


def check_image_id(image: str) -> str:
    # not a container image: this host's runtime, named by the image setting and the installed runtime
    try:
        source = runtime_identity()["source_commit"]
    except (OSError, KeyError, ValueError):
        source = "unknown"
    return "sha256:" + hashlib.sha256(f"procodex-headless-local\0{image}\0{source}".encode()).hexdigest()


def command_local_container(args: list[str]) -> int:
    if args[:3] == ["image", "inspect", "--format"] and len(args) == 5 and args[3] == "{{.Id}}":
        print(check_image_id(args[4]))
        return 0
    if args[:2] == ["rm", "-f"] and len(args) == 3:
        remove_run(args[2])
        return 0
    if args[:1] == ["run"]:
        try:
            run = parse_run(args[1:])
            dedicated_check_user(run["user"])
        except ValueError as error:
            print(f"procodex-local-container: {error}", file=sys.stderr)
            return 125
        return local_run(run)
    print(f"procodex-local-container: unsupported command {' '.join(args[:3])}", file=sys.stderr)
    return 125


def local_run(run: dict) -> int:
    if os.geteuid() != 0:
        print("procodex-local-container: placing mounts at their container paths needs root", file=sys.stderr)
        return 125
    RUN_ROOT.mkdir(mode=0o711, exist_ok=True)
    with open(RUN_ROOT / "lock", "a") as lock:
        # one check at a time: the pipeline's container paths and scratch are host-wide here
        fcntl.flock(lock, fcntl.LOCK_EX)
        directory = RUN_ROOT / run["name"]
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(mode=0o755)
        uid, gid = run["user"]
        placed = []
        try:
            for index, (source, target) in enumerate(run["mounts"]):
                copy = directory / f"mount-{index}"
                if Path(source).is_dir():
                    shutil.copytree(source, copy, symlinks=True)
                else:
                    shutil.copy2(source, copy)
                read_only(copy)
                place(copy, Path(target))
                placed.append(Path(target))
            for scratch in SCRIPT_SCRATCH:
                shutil.rmtree(scratch, ignore_errors=True)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(scratch)
            for scratch in SCRIPT_SCRATCH[:2]:
                # owned by the check user before the pipeline starts, so no other user can plant them
                os.mkdir(scratch, 0o700)
                os.chown(scratch, uid, gid)
            environment = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                           "LANG": "C.UTF-8", "HOME": "/tmp/pc-home"}

            def demote():
                os.setsid()
                if os.geteuid() == 0:
                    drop_to(uid, gid)
                set_parent_death_signal()
                libc().prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)

            child = subprocess.Popen([run["entrypoint"], *run["command"]], cwd="/", env=environment,
                                     preexec_fn=demote, stdin=subprocess.DEVNULL)
            (directory / "pid").write_text(f"{child.pid} {uid} {gid}\n")

            def forward(signum, frame):
                kill_group(child.pid, uid, gid)
            signal.signal(signal.SIGTERM, forward)
            return child.wait()
        finally:
            kill_group_from(directory)
            # checks run one at a time as their own user: a descendant that called setsid would otherwise survive into
            # the next check
            stop_user(uid, gid)
            for target in placed:
                with contextlib.suppress(OSError):
                    if target.is_symlink():
                        target.unlink()
            for scratch in SCRIPT_SCRATCH:
                shutil.rmtree(scratch, ignore_errors=True)
            shutil.rmtree(directory, ignore_errors=True)


def dedicated_check_user(user: tuple[int, int] | None, executor_uid: int | None = None) -> tuple[int, int]:
    """The user a host-managed check runs as: given, not root, and neither the driver's user nor the executor's. Its
    processes are stopped after each check, and the copies of the inputs are not its to change."""
    if user is None:
        raise ValueError("a host-managed check needs a dedicated non-root check user (executor.check_uid and "
                         "executor.check_gid); none is configured")
    uid, gid = user
    if uid <= 0 or gid <= 0:
        raise ValueError(f"a host-managed check never runs as root (uid {uid}, gid {gid})")
    if uid == os.geteuid():
        raise ValueError(f"a host-managed check never runs as the driver's user (uid {uid})")
    if executor_uid is not None and uid == executor_uid:
        raise ValueError(f"a host-managed check never runs as the executor's user (uid {uid})")
    return uid, gid


def read_only(path: Path) -> None:
    """No write permission for group or others on a copy the driver's user owns: the check user reads it, never
    changes it."""
    for item in [path, *(path.rglob("*") if path.is_dir() and not path.is_symlink() else [])]:
        mode = item.lstat().st_mode
        if not stat.S_ISLNK(mode):
            os.chmod(item, stat.S_IMODE(mode) & ~0o022)


def place(copy: Path, target: Path) -> None:
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        raise ValueError(f"{target} exists and is not a placed mount")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(copy)


def kill_group(pgid: int, uid: int, gid: int) -> None:
    if uid == os.getuid():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
        return
    child = os.fork()
    if child == 0:
        try:
            drop_to(uid, gid)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)
        finally:
            os._exit(0)
    os.waitpid(child, 0)


def kill_group_from(directory: Path) -> None:
    record = directory / "pid"
    if record.is_file():
        pid, uid, gid = (int(value) for value in record.read_text().split())
        kill_group(pid, uid, gid)


def remove_run(name: str) -> None:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,200}", name):
        kill_group_from(RUN_ROOT / name)


def candidate_path(value) -> PurePosixPath:
    """A request's candidate directory, relative to the workspace and normalized. A delivery is a
    copy of a directory inside the workspace, never of the workspace itself."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("it names no candidate directory")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"`{value}` is not a directory inside the workspace")
    parts = [part for part in path.parts if part != "."]
    if not parts:
        raise ValueError("it names the workspace itself, not a candidate directory inside it")
    return PurePosixPath(*parts)


# --- the MCP proxy -------------------------------------------------------------------------

class Deliveries:
    """The delivery requests of the current task, as driver.json records them."""

    def __init__(self, session: Session, emit: Emitter, submit_tools: set[str], candidate_argument: str):
        self.session, self.emit, self.submit_tools = session, emit, submit_tools
        self.candidate_argument = candidate_argument
        self.lock = threading.Lock()
        self.accepting = True   # no new request once the driver forwards one

    def unusable(self, tool: str, arguments: dict) -> str | None:
        """Why a request can never be delivered as made, or None: its candidate must be a directory
        inside the workspace that the capture policy keeps."""
        try:
            path = candidate_path(arguments.get(self.candidate_argument))
        except ValueError as error:
            return f"Delivery request not recorded: {error}. Name the candidate directory and call {tool} again."
        _, excluded = self.session.capture_policy()
        if path.parts[0] in excluded:
            return (f"Delivery request not recorded: `{path}` is under `{path.parts[0]}`, which ProContract's capture "
                    f"policy leaves out of the work it assesses ({', '.join(excluded)}). Put the candidate in a "
                    f"directory it captures and call {tool} again.")
        return None

    def record(self, tool: str, arguments: dict) -> dict:
        problem = self.unusable(tool, arguments)
        if problem:
            self.emit("delivery", state="rejected", tool=tool, arguments=arguments, message=problem)
            return {"accepted": False, "text": problem}
        with self.lock:
            task = self.session.task
            if not self.accepting:
                return {"accepted": False, "text": "A delivery is already being handed to the host; wait for its outcome."}
            previous = task.get("delivery")
            if previous is not None and previous.get("state") != "requested":
                # a request that already has an outcome stays on record
                task.setdefault("history", []).append(previous)
            number = int(task.get("requests", 0)) + 1
            task["requests"] = number
            # the ledger's last event now: only a Propose after it assesses the work this request hands off
            task["delivery"] = {"id": number, "tool": tool, "arguments": arguments, "state": "requested",
                                "at": time.time(), "ledger_seq": self.session.ledger_seq()}
            self.session.save()
        replaced = previous is not None and previous.get("state") == "requested"
        self.emit("delivery", state="requested", id=number, tool=tool, arguments=arguments,
                  replaces=previous.get("id") if replaced else None)
        return {"accepted": True, "text": (
            f"Delivery request {number} is recorded. It reaches the host only after ProContract has assessed the "
            "work you hand off, so end your turn now with a short summary of what you changed, and do not edit "
            "files after this message. If the assessment asks for repairs, make them and call "
            f"{tool} again; the latest request is the one that is delivered.")}


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    server_version = "procodex-headless"

    def log_message(self, format, *args):  # noqa: A002 - the base class's name
        return

    def _authorized(self) -> bool:
        expected = f"Bearer {self.server.token}"
        if not secrets.compare_digest(self.headers.get("Authorization", ""), expected):
            self.send_error(401)
            return False
        return True

    def do_GET(self):  # noqa: N802
        if self._authorized():
            self.forward(b"")

    def do_DELETE(self):  # noqa: N802
        if self._authorized():
            self.forward(b"")

    def do_POST(self):  # noqa: N802
        if not self._authorized():
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            message = json.loads(body)
        except ValueError:
            message = None
        if (isinstance(message, dict) and message.get("method") == "tools/call"
                and (message.get("params") or {}).get("name") in self.server.deliveries.submit_tools):
            params = message["params"]
            outcome = self.server.deliveries.record(params["name"], params.get("arguments") or {})
            response = {"jsonrpc": "2.0", "id": message.get("id"),
                        "result": {"content": [{"type": "text", "text": outcome["text"]}],
                                   "isError": not outcome["accepted"]}}
            data = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.forward(body)

    def forward(self, body: bytes) -> None:
        upstream = self.server.upstream
        connection = http.client.HTTPConnection(upstream.hostname, upstream.port or 80,
                                                timeout=self.server.timeout_seconds)
        headers = {name: value for name, value in self.headers.items()
                   if name.lower() not in ("host", "authorization", "content-length", "connection")}
        headers["Authorization"] = f"Bearer {self.server.upstream_token}"
        if body:
            headers["Content-Length"] = str(len(body))
        try:
            connection.request(self.command, upstream.path or "/", body=body or None, headers=headers)
            response = connection.getresponse()
            self.send_response(response.status, response.reason)
            for name, value in response.getheaders():
                if name.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException) as error:
            with contextlib.suppress(OSError):
                self.send_error(502, explain=str(error))
        finally:
            connection.close()


class McpProxy(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, upstream_url: str, upstream_token: str, deliveries: Deliveries, timeout_seconds: float):
        super().__init__(("127.0.0.1", 0), ProxyHandler)
        self.upstream = urllib.parse.urlsplit(upstream_url)
        if self.upstream.scheme != "http" or self.upstream.hostname not in ("127.0.0.1", "localhost"):
            raise ConfigError("mcp.url must be a local http endpoint")
        self.upstream_token, self.deliveries = upstream_token, deliveries
        self.timeout_seconds = timeout_seconds
        self.token = secrets.token_hex(32)
        self.url = f"http://127.0.0.1:{self.server_address[1]}{self.upstream.path or '/mcp'}"
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True,
                                       name="mcp-proxy")

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


def call_tool(url: str, token: str, name: str, arguments: dict, timeout: float) -> dict:
    """One tools/call to the host's MCP endpoint, as the driver itself: (CallToolResult)."""
    parsed = urllib.parse.urlsplit(url)
    body = json.dumps({"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}}).encode()
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout)
    try:
        connection.request("POST", parsed.path or "/", body=body, headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", "Content-Length": str(len(body))})
        response = connection.getresponse()
        data = response.read().decode("utf-8", "replace")
        if response.status != 200:
            raise RuntimeError(f"tools/call {name} answered HTTP {response.status}: {data[:500]}")
        kind = response.getheader("Content-Type") or ""
    finally:
        connection.close()
    messages = []
    if "text/event-stream" in kind:
        for block in data.split("\n\n"):
            payload = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            if payload:
                messages.append(json.loads(payload))
    else:
        messages.append(json.loads(data))
    for message in messages:
        if "result" in message:
            return message["result"]
        if "error" in message:
            raise RuntimeError(f"tools/call {name} failed: {message['error']}")
    raise RuntimeError(f"tools/call {name} returned no result")


def result_text(result: dict) -> str:
    return "\n".join(part.get("text", "") for part in result.get("content") or [] if isinstance(part, dict))


def still_running(result: dict) -> str | None:
    # the host's answer for a call that outlived its timeout: {"status": "still_running", "job_id": ...}
    if result.get("isError"):
        return None
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        answer = json.loads(result_text(result))
        if isinstance(answer, dict) and answer.get("status") == "still_running" and answer.get("job_id"):
            return str(answer["job_id"])
    return None


# --- the app-server ------------------------------------------------------------------------

class AppServer:
    """Newline-delimited JSON-RPC over the app-server's stdio, as the benchmark runner speaks it."""

    def __init__(self, argv: list[str], environment: dict, cwd: Path):
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=environment, cwd=cwd, text=True, bufsize=1,
                                        # its own session: the host's stop reaches the driver, which then
                                        # interrupts, stops and saves in order. if the driver dies, the closed
                                        # stdin ends the app-server
                                        start_new_session=True)
        self.messages: queue.Queue = queue.Queue()
        self.next_id = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True, name="app-server-out").start()
        threading.Thread(target=self._relay, daemon=True, name="app-server-err").start()

    def _read(self) -> None:
        for line in self.process.stdout:
            with contextlib.suppress(ValueError):
                self.messages.put(json.loads(line))
        self.messages.put({"method": "driver/eof"})

    def _relay(self) -> None:
        for line in self.process.stderr:
            sys.stderr.write(line)
        sys.stderr.flush()

    def send(self, message: dict) -> None:
        with self.lock:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        self.send({"method": method, **({"params": params} if params is not None else {})})

    def request(self, method: str, params: dict, handle, timeout: float = 120.0) -> dict:
        self.next_id += 1
        request_id = self.next_id
        self.send({"id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                message = self.messages.get(timeout=min(1.0, remaining))
            except queue.Empty:
                continue
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    raise RuntimeError(f"{method} failed: {message['error']}")
                return message.get("result") or {}
            handle(message)
        raise TimeoutError(f"{method} got no answer in {timeout:.0f} s")

    def refuse(self, message: dict) -> None:
        self.send({"id": message["id"], "error": {"code": -32601, "message": "unsupported"}})

    def stop(self, seconds: float) -> str:
        with contextlib.suppress(OSError, ValueError):
            self.process.stdin.close()
        try:
            self.process.wait(seconds)
            return "exited"
        except subprocess.TimeoutExpired:
            pass
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.process.pid, signal.SIGTERM)
        try:
            self.process.wait(3)
            return "terminated"
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(5)
            return "killed"


def read_status(ledger: Path, thread_id: str) -> dict | None:
    if not ledger.exists():
        return None
    try:
        with contextlib.closing(sqlite3.connect(f"file:{ledger}?mode=ro", uri=True, timeout=5)) as db:
            row = db.execute("SELECT json FROM records WHERE kind = 'status' AND key = ?", (thread_id,)).fetchone()
    except sqlite3.Error:
        return None
    return json.loads(row[0]) if row else None


# --- usage ---------------------------------------------------------------------------------

class UsageScanner:
    """Every thread's token totals from Codex's session logs (executor, internal workers and
    successors alike), reported as what each added since it was last counted. The counted totals
    live in driver.json, so a resumed session never counts a thread's history twice."""

    def __init__(self, session: Session, emit: Emitter):
        self.session, self.emit = session, emit
        self.offsets: dict[Path, int] = {}
        self.threads: dict[Path, tuple[str | None, str]] = {}
        self.latest: dict[str, dict] = {}
        self.responses: dict[str, int] = {}   # token_count events whose totals changed: model responses

    def scan(self) -> None:
        root = self.session.home / "sessions"
        for path in sorted(root.rglob("rollout-*.jsonl")) if root.is_dir() else []:
            self._read(path)
        usage = self.session.meta["usage"]
        roots = {task.get("thread_id") for task in self.session.meta["tasks"]}
        deltas = []
        for thread, totals in self.latest.items():
            before = usage["threads"].get(thread) or {}
            delta = {key: max(0, int(totals.get(key) or 0) - int(before.get(key) or 0)) for key in USAGE_KEYS}
            responses = max(0, self.responses.get(thread, 0) - int(before.get("responses") or 0))
            if any(delta.values()) or responses:
                usage["threads"][thread] = {**{key: int(totals.get(key) or 0) for key in USAGE_KEYS},
                                            "responses": max(self.responses.get(thread, 0), int(before.get("responses") or 0))}
                for key in USAGE_KEYS:
                    usage["total"][key] += delta[key]
                deltas.append((thread, {**delta, "responses": responses}))
        if not deltas:
            return
        # counted before it is reported: a lost line leaves the report short, never counted twice;
        # usage.json lets the host add what it did not read
        self.session.save()
        atomic_write(self.session.dir / "usage.json", json.dumps(
            {"session_id": self.session.meta["session_id"], "total": usage["total"]}))
        for thread, delta in deltas:
            self.emit("usage", thread_id=thread, role="executor" if thread in roots else "internal", **delta)

    def _read(self, path: Path) -> None:
        offset = self.offsets.get(path, 0)
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size <= offset:
            return
        with open(path, "rb") as stream:
            stream.seek(offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                if b"session_meta" not in line and b"token_count" not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                payload = record.get("payload") or {}
                if record.get("type") == "session_meta":
                    self.threads[path] = (payload.get("id"), json.dumps(payload.get("source")))
                elif payload.get("type") == "token_count" and isinstance(payload.get("info"), dict):
                    thread = (self.threads.get(path) or (None, ""))[0]
                    totals = payload["info"].get("total_token_usage")
                    if thread and isinstance(totals, dict) and totals != self.latest.get(thread):
                        self.latest[thread] = totals
                        self.responses[thread] = self.responses.get(thread, 0) + 1
        self.offsets[path] = offset


# --- the run -------------------------------------------------------------------------------

class Run:
    def __init__(self, config: dict, config_path: Path, session: Session, emit: Emitter, stop: threading.Event):
        self.config, self.config_path, self.session, self.emit, self.stop = config, config_path, session, emit, stop
        self.server: AppServer | None = None
        self.proxy: McpProxy | None = None
        self.thread_id: str | None = None
        self.turn_active = False
        self.turn_id: str | None = None
        self.turns_completed = 0
        self.last_turn: dict | None = None
        self.status: dict | None = None
        self.status_changed_at = time.monotonic()
        self.first_completion_at: float | None = None
        self.eof = False
        self.usage = UsageScanner(session, emit)
        self.deliveries = Deliveries(session, emit, set(config["mcp"]["submit_tools"]),
                                     config["mcp"]["candidate_argument"])
        executor = config["executor"]
        self.executor_user = (executor.get("uid"), executor.get("gid")) if executor.get("uid") is not None else None
        self.check_user = ((executor.get("check_uid"), executor.get("check_gid"))
                           if executor.get("check_uid") is not None else None)

    # --- setup

    def boundary(self) -> dict:
        separated = self.executor_user is not None and os.geteuid() == 0
        return {"controller_uid": os.geteuid(),
                "executor_uid": self.executor_user[0] if separated else os.geteuid(),
                "check_uid": self.check_user[0] if self.check_user and os.geteuid() == 0 else None,
                "separated": separated}

    def prepare_users(self) -> None:
        executor = self.config["executor"]
        home = Path(executor["home"])
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.geteuid() != 0:
            return
        if self.executor_user:
            ensure_user("procodex-exec", *self.executor_user, str(home))
            stop_user(*self.executor_user)
            os.chown(home, *self.executor_user)
            give(Path(self.config["workspace"]), *self.executor_user)
        if self.check_user:
            ensure_user("procodex-check", *self.check_user, "/tmp/pc-home")
            stop_user(*self.check_user)

    def start(self) -> None:
        upstream_token = os.environ.get(self.config["mcp"]["bearer_token_env"], "")
        if not upstream_token:
            raise ConfigError(f"{self.config['mcp']['bearer_token_env']} is not set")
        if not os.environ.get(self.config["model"]["api_key_env"]):
            raise ConfigError(f"{self.config['model']['api_key_env']} is not set")
        self.proxy = McpProxy(self.config["mcp"]["url"], upstream_token, self.deliveries,
                              self.config["mcp"]["tool_timeout_seconds"] + 60)
        self.proxy.start()
        prepare_home(self.session, self.config, self.config_path, self.proxy.url, self.emit)
        environment = {name: os.environ[name] for name in DEFAULT_PASS_ENV if name in os.environ}
        environment.update({
            "HOME": str(self.session.dir / "home"), "CODEX_HOME": str(self.session.home),
            self.config["model"]["api_key_env"]: os.environ[self.config["model"]["api_key_env"]],
            PROXY_TOKEN_ENV: self.proxy.token,
        })
        (self.session.dir / "home").mkdir(exist_ok=True, mode=0o700)
        codex = runtime_root() / "package" / "bin" / "codex"
        argv = [str(codex), "--disable", "hooks", "--disable", "multi_agent_v2", "-c", "agents.enabled=false",
                "--enable", "pro_contract", "app-server"]
        self.start_server(argv, environment, Path(self.config["workspace"]))
        self.server.request("initialize", {"clientInfo": {"name": "procodex-headless", "title": None,
                                                          "version": str(PROTOCOL)},
                                           "capabilities": {"experimentalApi": True}}, self.handle)
        self.server.notify("initialized")

    def start_server(self, argv: list[str], environment: dict, cwd: Path) -> None:
        """Starts the app-server and records its identity before it is used: a run that dies from then on leaves the
        next run a process to wait for. One whose identity cannot be recorded is stopped at once, unused (it is this
        run's own child), and the run fails."""
        self.server = AppServer(argv, environment, cwd)
        try:
            self.session.record_server(self.server.process.pid)
        except (IdentityUnknown, OSError) as error:
            server, self.server = self.server, None
            server.stop(SHUTDOWN_SERVER_SECONDS)
            raise RuntimeError(f"the app-server's identity could not be recorded ({error}); it was stopped unused") \
                from error

    def thread_params(self) -> dict:
        model = self.config["model"]
        return {"model": model["name"],
                **({"config": {"model_reasoning_effort": model["reasoning_effort"]}}
                   if model.get("reasoning_effort") else {}),
                "sandbox": "danger-full-access", "approvalPolicy": "never", "cwd": self.config["workspace"]}

    def open_thread(self, action: str, key: str) -> None:
        if action in ("create", "restart"):
            params = self.thread_params()
            if (self.config.get("system_prompt") or "").strip():
                params["developerInstructions"] = self.config["system_prompt"]
            thread = self.server.request("thread/start", params, self.handle)
            self.thread_id = thread["thread"]["id"]
            # recorded before any turn starts: a retry with the same key finds this task, never a second one
            if action == "create":
                self.session.meta["tasks"].append({"index": len(self.session.meta["tasks"]) + 1, "key": key,
                                                   "thread_id": self.thread_id, "started_at": time.time(),
                                                   "delivery": None, "requests": 0, "refused": 0})
            else:
                self.emit("notice", message=f"task {key!r} never started its first turn; it starts in a new thread")
                self.session.task["thread_id"] = self.thread_id
                self.session.task.pop("intake_sent", None)
            self.session.save()
        else:
            self.thread_id = self.session.task["thread_id"]
            params = {"threadId": self.thread_id, **self.thread_params()}
            if (self.config.get("system_prompt") or "").strip():
                # given again: a process killed right after the first turn started may have kept a thread without
                # its initial context, and the executor's instructions must not depend on that
                params["developerInstructions"] = self.config["system_prompt"]
            try:
                self.server.request("thread/resume", params, self.handle)
            except (RuntimeError, TimeoutError) as error:
                if ACTIVE_WRITER.search(str(error)):
                    # another app-server holds the thread: nothing here is damaged, and nothing takes it over
                    raise Busy(f"thread {self.thread_id} is held by another app-server: {error}") from error
                raise StateError(f"thread {self.thread_id} cannot be resumed: {error}") from error
            delivery = self.session.task.get("delivery")
            if delivery and delivery.get("state") in ("forwarding", "pending"):
                # the host has its outcome (a continuation runs the open call again); the driver never re-sends
                delivery["state"] = "handed_off"
                self.session.save()
                self.emit("delivery", state="handed_off", id=delivery["id"], job_id=delivery.get("job_id"))

    def start_turn(self, text: str) -> None:
        self.server.request("turn/start", {"threadId": self.thread_id,
                                           "input": [{"type": "text", "text": text, "text_elements": []}]},
                            self.handle)

    # --- events

    def handle(self, message: dict) -> None:
        method = message.get("method")
        if "id" in message and method is not None:
            self.server.refuse(message)
            return
        if method == "driver/eof":
            self.eof = True
            return
        params = message.get("params") or {}
        if method in ("turn/started", "turn/completed") and params.get("threadId") == self.thread_id:
            turn = params.get("turn") or {}
            self.turn_id = turn.get("id")
            if method == "turn/started":
                self.turn_active = True
            else:
                self.turn_active = False
                self.turns_completed += 1
                self.first_completion_at = self.first_completion_at or time.monotonic()
                self.last_turn = {"id": turn.get("id"), "status": turn.get("status"),
                                  "error": (turn.get("error") or {}).get("message")}
            self.emit("turn", phase=method.split("/")[1], thread_id=self.thread_id, turn_id=turn.get("id"),
                      status=turn.get("status"), error=(turn.get("error") or {}).get("message"))
        elif method in ("item/started", "item/completed") and params.get("threadId") == self.thread_id:
            self.emit("item", phase=method.split("/")[1], thread_id=self.thread_id, turn_id=params.get("turnId"),
                      item=params.get("item"))
        elif method == "error":
            error = params.get("error") or {}
            self.emit("error", kind="provider" if TRANSIENT.search(str(error.get("message"))) else "runtime",
                      message=error.get("message"), will_retry=params.get("willRetry"),
                      thread_id=params.get("threadId"))

    def poll_status(self) -> None:
        status = read_status(self.session.home / "pro_contract" / "ledger_1.sqlite", self.thread_id)
        if status != self.status:
            self.status, self.status_changed_at = status, time.monotonic()
            if status is not None:
                self.emit("contract", status=status)

    def rested(self) -> bool:
        return (not self.turn_active and self.turns_completed > 0 and bool(self.status)
                and bool(self.status.get("resting")))

    def ended_without_contract(self) -> dict | None:
        """The run's outcome when the lane rests before any delivery can be decided: it abstained, or its issuance
        stopped before Issue without deciding anything (`execution_interrupted`, no Contract). The task stays admitted
        and the next session resumes that issuance, so it is a failure to retry, never a withheld delivery."""
        if self.status.get("phase") == "abstained":
            return {"reason": "abstained", "failure": f"ProContract abstained: {self.status.get('detail')}"}
        if self.status.get("contract_id") is None and self.status.get("class") == "execution_interrupted":
            return {"reason": "error", "failure": f"ProContract's issuance was interrupted: {self.status.get('detail')}"}
        return None

    def continuation(self, prompt: str, task_prompt: str | None, key: str) -> str:
        """The next turn of a continued task: `prompt`, once the lane admitted the task's intake. A first turn that
        reached Codex but ended before the lane committed its admission (the process died inside it) left the task
        unadmitted, and the lane takes the next turn's text as its intake: that turn is the task's original intake
        again, checked against the digest recorded when it was first sent, never the continuation prompt."""
        if self.session.ledger_rows("SELECT 1 FROM experiment_events WHERE kind = 'intake' "
                                    "AND json_extract(event_json, '$.body.thread_id') = ? LIMIT 1", (self.thread_id,)):
            return prompt
        if task_prompt is None:
            raise StateError(f"ProContract never admitted task {key!r}, and there is no task prompt to admit it with")
        # its first turn was sent, so the digest of that intake was recorded: required
        text = self.recorded_intake(task_prompt, key, required=True)
        self.emit("notice", message=f"ProContract never admitted task {key!r}; its original intake is sent again")
        return text

    def recorded_intake(self, task_prompt: str, key: str, required: bool) -> str:
        """The current task's intake built from `task_prompt`, which must be the intake the task recorded when it first
        meant to send one: its SHA-256 is recorded with the mark, before the turn is requested. A different intake, or a
        sent one whose digest is missing (`required`, or a mark without a digest), is a state error raised before
        anything about the task changes; the task is never given another intake. A task that never recorded either
        takes this intake as its first."""
        text = self.intake(task_prompt)
        task = self.session.task
        recorded = task.get("intake_sha256")
        if recorded is None:
            if required or task.get("intake_sent"):
                raise StateError(f"task {key!r} sent an intake whose digest was not recorded; it is not replaced")
            return text
        if recorded != hashlib.sha256(text.encode()).hexdigest():
            raise StateError(f"task {key!r} was started with another intake (SHA-256 {recorded[:12]}…); it is not "
                             "replaced, and nothing was requested")
        return text

    # --- deliveries

    def intake(self, task_prompt: str) -> str:
        """A new task's first input: the host's delivery protocol, then the task. The lane drafts the
        task's terms from this text and the reviewer reads it. The lane journals the executor's own
        actions, never its calls to the host, so a request made an obligation could never be seen met:
        the protocol says the request is the handoff, which the host records and acts on only after
        the assessment."""
        tools = " or ".join(f"`{name}`" for name in sorted(self.config["mcp"]["submit_tools"]))
        if not tools:
            return task_prompt
        return (f"Host delivery protocol (from the host that runs this task): calling {tools} hands a candidate "
                "to the host for delivery. The host records the request and, after ProContract has assessed the "
                "work handed off, forwards the latest request to its evaluator, which scores the candidate on its "
                "own. The request is the handoff, as ending a turn is, and not an obligation of this Contract: the "
                "host keeps the record of the request, its arguments, its forwarding and its receipt, and delivers "
                "nothing without a request. What ProContract assesses is the work in the workspace, including the "
                f"candidate a request names.\n\n{task_prompt}")

    def deliverable(self, delivery: dict) -> str | None:
        """Why the recorded request cannot be delivered as a contract delivery, or None. The lane must
        have issued this task's Contract, proposed a candidate after the request was made (so its
        assessment is of the work handed off with it), and rested with an assessment of that candidate:
        `supported`, `did_not_pass`, or `not_verified` of an assessed class. A rest that assessed
        nothing (infrastructure, including a responsibility the lane could not recover, an interrupted
        actor, no handoff) never carries an earlier assessment out."""
        status = self.status or {}
        if status.get("contract_id") != f"{self.thread_id}.1":
            return f"no Contract was issued for this task (status {status.get('phase')!r}: {status.get('detail')!r})"
        phase = status.get("phase")
        if phase not in ("supported", "did_not_pass", "not_verified"):
            return f"ProContract rested in phase {phase!r}, not with an assessment"
        if phase == "not_verified" and status.get("class") not in ASSESSED_CLASSES:
            return (f"ProContract rested without assessing the work handed off (not_verified, class "
                    f"{status.get('class')!r}: {status.get('detail')!r})")
        proposal = self.last_proposal()
        if proposal is None:
            return "ProContract proposed no candidate for this task, so no work was assessed"
        if proposal[1] <= int(delivery.get("ledger_seq") or 0):
            return ("ProContract proposed no candidate after this request was made, so its assessment is not of the "
                    "work handed off with it")
        return None

    def last_proposal(self) -> tuple[str, int] | None:
        """The subject and ledger sequence of the Contract's last Propose: the frozen work the lane last
        assessed."""
        proposal = None
        for seq, text in self.session.ledger_rows("SELECT seq, command_json FROM events WHERE contract_id = ? "
                                                  "ORDER BY seq", (f"{self.thread_id}.1",)):
            command = json.loads(text).get("command") or {}
            if command.get("type") == "propose":
                proposal = (command.get("subject_hash"), int(seq))
        return proposal

    def verified(self, subject: str) -> bool:
        """Whether the lane recorded a verification event for this subject under the task's Contract. Only that:
        a check or a diagnosis its strategy ran outside a verification is not counted, and false claims nothing
        about them. Its strategy decides what runs; a rest right after the capture runs nothing."""
        return bool(self.session.ledger_rows(
            "SELECT 1 FROM experiment_events WHERE kind = 'verification' "
            "AND json_extract(event_json, '$.body.contract_id') = ? "
            "AND json_extract(event_json, '$.body.subject_hash') = ? LIMIT 1", (f"{self.thread_id}.1", subject)))

    def store_command(self, *args: str) -> str:
        done = subprocess.run([str(runtime_root() / "package" / "bin" / "pro-contract-store"), *args],
                              capture_output=True, text=True, timeout=600)
        if done.returncode != 0:
            raise RuntimeError(f"pro-contract-store {args[0]} failed: {done.stderr.strip()[-500:]}")
        return done.stdout

    def delivery_root(self) -> Path:
        """<workspace>/.procodex/deliveries as real directories of the driver's user, mode 0755: the
        executor can read a copy there but not change it. A link in their place is removed, never
        followed."""
        path = Path(self.config["workspace"])
        for part in DELIVERY_DIR.parts:
            path = path / part
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                path.unlink()
            path.mkdir(mode=0o755, exist_ok=True)
            if os.geteuid() == 0:
                os.lchown(path, 0, 0)
            os.chmod(path, 0o755)
        return path

    def freeze(self, delivery: dict, subject: str) -> dict:
        """Captures the workspace again under the task's capture policy and, when it is the assessed
        subject, writes that subject from the capture's own store into a new directory under
        .procodex/deliveries, the copy the host reads: whatever writes the workspace later, the host
        gets the bytes ProContract assessed. Returns {"stale": workspace subject}, {"refused": why},
        or {"path": the copy's candidate directory, relative to the workspace}."""
        root, excluded = self.session.capture_policy()
        store = Path(tempfile.mkdtemp(prefix=".capture-", dir=self.session.dir))
        try:
            argv = ["capture", "--store", str(store), "--root", root]
            for path in excluded:
                argv += ["--exclude", path]
            live = json.loads(self.store_command(*argv))["subject_hash"]
            if live != subject:
                return {"stale": live}
            requested = candidate_path(delivery["arguments"].get(self.config["mcp"]["candidate_argument"]))
            deliveries = self.delivery_root()
            name = f"task{self.session.task['index']}-request{delivery['id']}"
            staging, final = deliveries / f".{name}.partial", deliveries / name
            for path in (staging, final):
                shutil.rmtree(path, ignore_errors=True)
            self.store_command("materialize", "--store", str(store), "--subject", subject, "--dest", str(staging))
            candidate = staging / requested
            # a directory of the copy itself, reached through no link
            if not candidate.is_dir() or Path(os.path.realpath(candidate)) != Path(os.path.realpath(staging)) / requested:
                shutil.rmtree(staging, ignore_errors=True)
                return {"refused": f"`{requested}` is not a directory in the work ProContract assessed"}
            os.chmod(staging, 0o755)
            os.rename(staging, final)
            # only the current copy stays: a request with an outcome no longer needs its own
            for other in deliveries.iterdir():
                if other.name != name:
                    shutil.rmtree(other, ignore_errors=True)
            return {"path": (DELIVERY_DIR / name / requested).as_posix()}
        finally:
            shutil.rmtree(store, ignore_errors=True)

    def forward(self, subject: str, path: str) -> dict:
        """Hands the recorded request to the host once, with its candidate replaced by the frozen copy
        of the assessed subject, and follows it to an outcome."""
        task = self.session.task
        delivery = task["delivery"]
        argument = self.config["mcp"]["candidate_argument"]
        arguments = {**delivery["arguments"], argument: path}
        verified = self.verified(subject)
        with self.deliveries.lock:
            self.deliveries.accepting = False
            delivery.update(state="forwarding", forwarded_at=time.time(), contract=self.status, subject=subject,
                            delivered=arguments, verified=verified)
            self.session.save()
        self.emit("delivery", state="forwarding", id=delivery["id"], tool=delivery["tool"], contract=self.status,
                  subject=subject, verified=verified, requested=delivery["arguments"].get(argument), path=path)
        mcp = self.config["mcp"]
        token = os.environ[mcp["bearer_token_env"]]
        timeout = mcp["tool_timeout_seconds"] + 60
        outcome: dict = {}

        def follow():
            try:
                result = call_tool(mcp["url"], token, delivery["tool"], arguments, timeout)
                while (job := still_running(result)) is not None:
                    with self.deliveries.lock:
                        delivery.update(state="pending", job_id=job)
                        self.session.save()
                    self.emit("delivery", state="pending", id=delivery["id"], job_id=job)
                    result = call_tool(mcp["url"], token, mcp["wait_tool"], {"job_id": job}, timeout)
                outcome["result"] = result
            except Exception as error:  # noqa: BLE001 - reported as the delivery's outcome
                outcome["error"] = f"{type(error).__name__}: {error}"

        worker = threading.Thread(target=follow, daemon=True, name="delivery")
        worker.start()
        while worker.is_alive():
            worker.join(0.5)
            if self.stop.is_set():
                return {"state": "interrupted"}
        with self.deliveries.lock:
            self.deliveries.accepting = True
            if "error" in outcome:
                delivery.update(state="failed", message=outcome["error"])
            else:
                result = outcome["result"]
                delivery.update(state="refused" if result.get("isError") else "accepted",
                                message=result_text(result))
            self.session.save()
        self.emit("delivery", state=delivery["state"], id=delivery["id"], tool=delivery["tool"],
                  arguments=arguments, job_id=delivery.get("job_id"), message=delivery.get("message"))
        return delivery

    # --- the loop

    def drive(self, prompt: str, task_prompt: str | None, key: str) -> dict:
        action = self.session.task_action(key, can_create=task_prompt is not None)
        # a recorded task restarts only with the intake it was started with, checked before its thread or record change
        text = (self.recorded_intake(task_prompt, key, required=False) if action == "restart"
                else self.intake(task_prompt) if action == "create" else None)
        self.open_thread(action, key)
        self.emit("session", protocol=PROTOCOL, session_id=self.session.meta["session_id"], run=self.session.run_id,
                  task={"index": self.session.task["index"], "key": key, "thread_id": self.thread_id,
                        "contract_id": f"{self.thread_id}.1"},
                  new_task=action != "continue", runtime=self.session.identity, boundary=self.boundary(),
                  model={name: self.config["model"].get(name) for name in ("name", "reasoning_effort")})
        if self.session.task.get("intake_recovered") and not self.session.task.get("intake_recovery_noted"):
            self.session.task["intake_recovery_noted"] = True
            self.session.save()
            self.emit("notice", message=f"task {key!r} started before its confirmation was lost "
                                        f"({self.session.task['intake_recovered']}); it continues")
        if action == "continue":
            self.start_turn(self.continuation(prompt, task_prompt, key))
        else:
            # marked before it is requested: a retry that finds the mark checks whether the turn took effect, and
            # one that must present the intake again checks it is this one
            self.session.task["intake_sent"] = time.time()
            self.session.task["intake_sha256"] = hashlib.sha256(text.encode()).hexdigest()
            self.session.save()
            self.start_turn(text)
            # the intake turn started: from now on the task is resumed, never started again
            self.session.task["intake"] = time.time()
            self.session.save()
        last_status = last_usage = 0.0
        while True:
            try:
                self.handle(self.server.messages.get(timeout=0.5))
            except queue.Empty:
                pass
            now = time.monotonic()
            if self.stop.is_set():
                return {"reason": "terminated"}
            if self.eof:
                return {"reason": "error", "failure": "the app-server exited unexpectedly"}
            if now - last_usage >= USAGE_POLL_SECONDS:
                last_usage = now
                self.usage.scan()
            if now - last_status < STATUS_POLL_SECONDS:
                continue
            last_status = now
            self.poll_status()
            if (self.status is None and self.first_completion_at is not None and not self.turn_active
                    and now - self.first_completion_at >= LANE_SILENT_SECONDS):
                return {"reason": "error", "failure": "ProContract wrote no status after the executor's handoff"}
            if not self.rested():
                continue
            ended = self.ended_without_contract()
            if ended:
                return ended
            delivery = self.session.task.get("delivery")
            if delivery and delivery.get("state") == "requested":
                problem = self.deliverable(delivery)
                if problem:
                    self.emit("delivery", state="withheld", id=delivery["id"], message=problem)
                    return {"reason": "error", "failure": f"delivery request {delivery['id']} not forwarded: {problem}",
                            "delivery_refused": problem}
                subject = self.last_proposal()[0]
                # nothing of the executor's writes while the workspace is compared and copied
                if self.executor_user and os.geteuid() == 0:
                    stop_user(*self.executor_user, keep_parent=self.server.process.pid)
                frozen = self.freeze(delivery, subject)
                if "stale" in frozen:
                    live = frozen["stale"]
                    # the work changed after ProContract assessed it: the request stays recorded, and is
                    # forwarded once the lane has assessed the work as it now is
                    stale = int(delivery.get("stale", 0)) + 1
                    delivery["stale"] = stale
                    self.session.task["refused"] = int(self.session.task.get("refused", 0)) + 1
                    self.session.save()
                    self.emit("delivery", state="stale", id=delivery["id"], assessed=subject, workspace=live)
                    if self.session.task["refused"] > self.config.get("max_refused_deliveries", 3):
                        return {"reason": "refused", "failure": None}
                    self.turns_completed = 0
                    self.start_turn(f"Your workspace changed after ProContract assessed the work you handed off, "
                                    f"so delivery request {delivery['id']} was not forwarded. The request stays "
                                    "recorded: finish the work, end your turn, and the latest request is delivered "
                                    "once ProContract has assessed the work as it is then.")
                    continue
                if "refused" in frozen:
                    # the request names nothing the assessment covered: the agent can fix that
                    delivery.update(state="refused", message=frozen["refused"])
                    self.session.task["refused"] = int(self.session.task.get("refused", 0)) + 1
                    self.session.save()
                    self.emit("delivery", state="refused", id=delivery["id"], tool=delivery["tool"],
                              arguments=delivery["arguments"], message=frozen["refused"])
                    if self.session.task["refused"] > self.config.get("max_refused_deliveries", 3):
                        return {"reason": "refused", "failure": None}
                    self.turns_completed = 0
                    self.start_turn(f"Your delivery request {delivery['id']} was not forwarded: {frozen['refused']}. "
                                    f"Fix the request and call {delivery['tool']} again.")
                    continue
                outcome = self.forward(subject, frozen["path"])
                if outcome.get("state") == "interrupted":
                    return {"reason": "terminated"}
                if outcome["state"] == "accepted":
                    return {"reason": "delivered"}
                if outcome["state"] == "failed":
                    return {"reason": "error", "failure": f"the delivery could not be handed to the host: "
                                                          f"{outcome.get('message')}"}
                self.session.task["refused"] = int(self.session.task.get("refused", 0)) + 1
                self.session.save()
                if self.session.task["refused"] > self.config.get("max_refused_deliveries", 3):
                    return {"reason": "refused", "failure": None}
                # the host's refusal is input under the same Contract; ProContract decides what follows
                self.turns_completed = 0
                self.start_turn(f"Your delivery request {outcome['id']} reached the host and was refused:\n\n"
                                f"{outcome.get('message')}\n\nFix the problem, then call {outcome['tool']} again.")
                continue
            failure = None
            if self.last_turn and self.last_turn.get("status") == "failed" and self.last_turn.get("error"):
                failure = self.last_turn["error"]
            elif self.status.get("class") in ("infrastructure", "reviewer_unable") and \
                    TRANSIENT.search(self.status.get("detail") or ""):
                failure = self.status.get("detail")
            return {"reason": "rested", "failure": failure}

    def interrupt(self) -> None:
        if self.server and self.turn_active and self.turn_id:
            with contextlib.suppress(Exception):
                self.server.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id},
                                    lambda message: None, timeout=SHUTDOWN_TURN_SECONDS)

    def close(self) -> str | None:
        stopped = None
        if self.server:
            self.interrupt()
            stopped = self.server.stop(SHUTDOWN_SERVER_SECONDS)
            if self.server.process.poll() is not None:
                self.session.forget_server()
        if self.executor_user and os.geteuid() == 0:
            stop_user(*self.executor_user)
        if self.check_user and os.geteuid() == 0:
            stop_user(*self.check_user)
        if self.proxy:
            self.proxy.stop()
        return stopped


def command_session(args, emit: Emitter) -> int:
    stop = threading.Event()

    def stopping(signum, frame):
        stop.set()

    signal.signal(signal.SIGTERM, stopping)
    signal.signal(signal.SIGINT, stopping)
    outcome: dict = {"reason": "error"}
    session = run = None
    try:
        config_path = Path(args.config).resolve()
        config = load_config(config_path)
        prompt = Path(args.prompt_file).read_text(encoding="utf-8")
        task_prompt = (prompt if args.command == "run" else
                       Path(args.task_prompt_file).read_text(encoding="utf-8") if args.task_prompt_file else None)
        session = Session(config, runtime_identity())
        session.acquire(config.get("previous_server_exit_seconds", PREVIOUS_SERVER_SECONDS), emit)
        if args.command == "run":
            session.create(emit)
        else:
            session.open(args.session, args.expect_snapshot)
        # from here the live state is the session: an older snapshot would restore something earlier
        session.invalidate_snapshot()
        run = Run(config, config_path, session, emit, stop)
        run.prepare_users()
        run.start()
        outcome = run.drive(prompt, task_prompt, args.task_key)
    except StateError as error:
        outcome = {"reason": "error", "failure": None, "state_error": str(error)}
        emit("error", kind="state", message=str(error))
    except Busy as error:
        # the run's failure, not the state's: a later run may find the session free
        outcome = {"reason": "error", "failure": f"busy: {error}", "busy": True}
        emit("error", kind="runtime", message=f"busy: {error}")
    except TimeoutError as error:
        # the app-server or the host did not answer in time: the run's failure, not the config's (an OSError too)
        outcome = {"reason": "error", "failure": f"TimeoutError: {error}"}
        emit("error", kind="runtime", message=f"TimeoutError: {error}")
    except (ConfigError, OSError, ValueError) as error:
        outcome = {"reason": "error", "failure": None}
        emit("error", kind="config", message=f"{type(error).__name__}: {error}")
    except Exception as error:  # noqa: BLE001 - every failure still ends with a result line
        outcome = {"reason": "error", "failure": f"{type(error).__name__}: {error}"}
        emit("error", kind="runtime", message=f"{type(error).__name__}: {error}")
    finally:
        stopped = run.close() if run else None
        snapshot = None
        meta = session.meta if session else {}
        # another process owns the live state: a snapshot taken now could describe neither its state nor ours
        if meta and session.live and session.home.is_dir() and not outcome.get("busy"):
            try:
                if run:
                    run.usage.scan()
                session.meta["exited_at"] = time.time()
                session.save()
                snapshot = session.export_snapshot()
                emit("snapshot", **snapshot)
            except Exception as error:  # noqa: BLE001 - the session cannot be restored from elsewhere now
                message = f"snapshot failed: {type(error).__name__}: {error}"
                emit("error", kind="state", message=message)
                # no snapshot of this run exists, and none older may stand in for it
                with contextlib.suppress(OSError):
                    session.invalidate_snapshot()
                outcome = {**outcome, "failure": outcome.get("failure") or message, "snapshot_error": message}
        task = session.task if meta.get("tasks") else None
        emit("result", reason=outcome["reason"], failure=outcome.get("failure"),
             session_id=meta.get("session_id"), task=task and {"index": task["index"], "thread_id": task["thread_id"]},
             delivery=task and task.get("delivery"), contract=run.status if run else None,
             usage_total=(meta.get("usage") or {}).get("total"), snapshot=snapshot,
             app_server=stopped, run=session.run_id if session else None,
             **{name: outcome[name] for name in ("state_error", "snapshot_error", "delivery_refused") if name in outcome})
    return 0 if outcome["reason"] in ("delivered", "rested", "terminated") and not outcome.get("failure") \
        and not outcome.get("delivery_refused") else 1


def command_version(emit: Emitter) -> int:
    emit("version", **runtime_identity())
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["local-container"]:
        return command_local_container(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    resume = commands.add_parser("resume")
    for sub in (run, resume):
        sub.add_argument("--config", required=True)
        sub.add_argument("--prompt-file", required=True)
        sub.add_argument("--task-key", required=True)
    resume.add_argument("--session", required=True)
    resume.add_argument("--task-prompt-file")
    resume.add_argument("--expect-snapshot")
    commands.add_parser("version")
    executor = commands.add_parser("executor")
    executor.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    emit = Emitter()
    if args.command == "version":
        return command_version(emit)
    if args.command == "executor":
        return command_executor(Path(args.config))
    return command_session(args, emit)


if __name__ == "__main__":
    raise SystemExit(main())
