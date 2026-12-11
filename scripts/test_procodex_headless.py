"""The headless driver's own mechanics, without a native binary or a model.

The native lane under the driver is covered by the host's integration tests against a built package. These tests cover
what the driver alone decides: its strict config, the snapshot's integrity and compatibility checks, usage counted once
across processes, the submit gate in the MCP proxy, and the check runner's refusal of anything but the pipeline's
own `docker` commands.
"""

import gzip
import http.server
import io
import json
import os
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

import procodex_headless as headless

IDENTITY = {"source_commit": "a" * 40, "version": "0.0.0", "target": "x", "profile": "release", "codex_sha256": "b",
            "install": None, "driver_sha256": "c", "protocol": headless.PROTOCOL,
            "checkpoint_format": headless.CHECKPOINT_FORMAT}


def config(state_dir, **changes):
    value = {
        "protocol": headless.PROTOCOL, "state_dir": str(state_dir), "workspace": "/workspace",
        "model": {"name": "gpt-x", "reasoning_effort": "high", "base_url": "http://proxy/v1", "api_key_env": "KEY"},
        "system_prompt": "be brief",
        "mcp": {"url": "http://127.0.0.1:1/mcp", "bearer_token_env": "TOKEN", "tool_timeout_seconds": 60,
                "submit_tools": ["submit_candidate"], "candidate_argument": "candidate", "wait_tool": "wait_job"},
        "executor": {"uid": None, "gid": None, "check_uid": None, "check_gid": None, "home": "/tmp/exec-home"},
        "task": {"check": None},
    }
    value.update(changes)
    return value


def written(directory, value):
    path = Path(directory) / "config.json"
    path.write_text(json.dumps(value))
    return path


class Collected:
    def __init__(self):
        self.events = []

    def __call__(self, event, /, **fields):
        self.events.append({"type": event, **fields})

    def of(self, kind):
        return [event for event in self.events if event["type"] == kind]


class ConfigTest(unittest.TestCase):
    def test_a_valid_config_loads_and_unknown_or_mistyped_keys_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(headless.load_config(written(tmp, config(tmp)))["model"]["name"], "gpt-x")
            for broken in (config(tmp, surprise=1),
                           config(tmp, protocol=headless.PROTOCOL + 1),
                           config(tmp, task={"check_timeout_seconds": True}),
                           config(tmp, model={"name": "m", "base_url": "u", "api_key_env": "K", "reasoning_effort": "huge"}),
                           config(tmp, executor={"uid": 5, "home": "/h"}),
                           config(tmp, workspace="relative")):
                with self.subTest(broken=broken), self.assertRaises(headless.ConfigError):
                    headless.load_config(written(tmp, broken))


class SnapshotTest(unittest.TestCase):
    def session(self, tmp):
        session = headless.Session(config(tmp), IDENTITY)
        session.create(Collected())
        session.meta["tasks"].append({"index": 1, "thread_id": "t1"})
        session.save()
        (session.home / "pro_contract").mkdir()
        (session.home / "pro_contract" / "ledger_1.sqlite").write_bytes(b"ledger \x00 bytes")
        (session.home / "sessions").mkdir()
        (session.home / "sessions" / "rollout-1.jsonl").write_text('{"proxy": "http://secret-host/v1"}\n')
        (session.home / "config.toml").write_text('base_url = "http://secret-host/v1"\n')
        return session

    def test_a_snapshot_restores_the_same_files_and_never_carries_the_written_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = self.session(tmp)
            record = session.export_snapshot()
            original = {name: path.read_bytes() for name, path in session.snapshot_files()}
            for name in ("codex-home", "driver.json"):
                path = Path(tmp) / name
                headless.shutil.rmtree(path) if path.is_dir() else path.unlink()

            restored = headless.Session(config(tmp), IDENTITY)
            restored.open(session.meta["session_id"], record["sha256"])

            self.assertEqual({name: path.read_bytes() for name, path in restored.snapshot_files()}, original)
            self.assertFalse((restored.home / "config.toml").exists())

    def test_damaged_unexpected_or_incompatible_snapshots_are_refused(self):
        def tamper(path):
            with tarfile.open(path, "r:gz") as archive:
                members = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
            buffer = io.BytesIO()
            with gzip.GzipFile(fileobj=buffer, mode="wb") as zipped, tarfile.open(fileobj=zipped, mode="w") as archive:
                for member, data in members:
                    if member.name.endswith("ledger_1.sqlite"):
                        data = b"changed"
                        member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
            path.write_bytes(buffer.getvalue())

        cases = {
            "digest": lambda session, record: record.update(sha256="0" * 64),
            "member": lambda session, record: (tamper(session.snapshot_path), record.update(sha256=None)),
            "runtime": lambda session, record: None,
        }
        for name, damage in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                session = self.session(tmp)
                record = session.export_snapshot()
                damage(session, record)
                headless.shutil.rmtree(session.home)
                session.meta_path.unlink()
                identity = {**IDENTITY, "source_commit": "d" * 40} if name == "runtime" else IDENTITY
                with self.assertRaises(headless.StateError):
                    headless.Session(config(tmp), identity).open(session.meta["session_id"], record["sha256"])
                # nothing is half restored: the next attempt sees the same missing state
                self.assertFalse(session.home.exists())

    def test_once_the_live_state_is_used_no_earlier_snapshot_can_stand_in_for_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = self.session(tmp)
            record = session.export_snapshot()
            reopened = headless.Session(config(tmp), IDENTITY)
            reopened.open(session.meta["session_id"], record["sha256"])
            self.assertFalse(reopened.live)
            reopened.invalidate_snapshot()
            self.assertTrue(reopened.live)
            self.assertFalse(reopened.snapshot_path.exists() or (Path(tmp) / "snapshot.json").exists())
            # a snapshot names the run that wrote it and the task it holds
            self.assertEqual(reopened.export_snapshot()["run"], reopened.run_id)

    def test_a_new_session_moves_an_earlier_one_aside_instead_of_reusing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = self.session(tmp)
            events = Collected()
            second = headless.Session(config(tmp), IDENTITY)
            second.create(events)
            self.assertNotEqual(first.meta["session_id"], second.meta["session_id"])
            self.assertEqual(list(second.home.iterdir()), [])
            aside = [path for path in Path(tmp).iterdir() if path.name.startswith("replaced-")]
            self.assertEqual(len(aside), 1)
            self.assertTrue((aside[0] / "codex-home" / "pro_contract" / "ledger_1.sqlite").is_file())
            self.assertEqual(len(events.of("notice")), 1)


class TaskKeyTest(unittest.TestCase):
    def test_the_key_decides_whether_a_task_continues_or_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = headless.Session(config(tmp), IDENTITY)
            session.create(Collected())
            # nothing yet: generation 1 starts, and only from a task prompt
            self.assertEqual(session.task_action("generation-1", can_create=True), "create")
            with self.assertRaises(headless.StateError):
                session.task_action("generation-1", can_create=False)
            # recorded, but its first turn never started (no thread kept, no Contract): it starts again
            session.meta["tasks"].append({"index": 1, "key": "generation-1", "thread_id": "t1"})
            self.assertEqual(session.task_action("generation-1", can_create=True), "restart")
            with self.assertRaises(headless.StateError):
                session.task_action("generation-1", can_create=False)
            # once its intake turn started, a retry of generation 1, even with a task prompt, continues it
            session.meta["tasks"][-1]["intake"] = 1.0
            self.assertEqual(session.task_action("generation-1", can_create=True), "continue")
            self.assertEqual(session.task_action("generation-1", can_create=False), "continue")
            # generation 2 starts once; a retry after it started continues it
            self.assertEqual(session.task_action("generation-2", can_create=True), "create")
            session.meta["tasks"].append({"index": 2, "key": "generation-2", "thread_id": "t2", "intake": 2.0})
            self.assertEqual(session.task_action("generation-2", can_create=True), "continue")
            # an earlier task is never reopened
            with self.assertRaises(headless.StateError):
                session.task_action("generation-1", can_create=True)

    def test_a_first_turn_sent_without_a_confirmation_continues_once_anything_shows_it_took_effect(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = headless.Session(config(tmp), IDENTITY)
            session.create(Collected())
            session.meta["tasks"].append({"index": 1, "key": "generation-1", "thread_id": "t1", "intake_sent": 1.0})
            # sent, but nothing of it kept anywhere: it provably did not take effect, so it starts again
            self.assertEqual(session.task_action("generation-1", can_create=True), "restart")
            # the lane recorded its intake (the Contract may already be issued): the same task continues
            ledger = session.home / "pro_contract" / "ledger_1.sqlite"
            ledger.parent.mkdir()
            with headless.sqlite3.connect(ledger) as db:
                db.execute("CREATE TABLE experiment_events (seq INTEGER, kind TEXT, event_json TEXT)")
                db.execute("INSERT INTO experiment_events VALUES (1, 'intake', ?)",
                           (json.dumps({"kind": "intake", "body": {"thread_id": "t1"}}),))
            self.assertEqual(session.task_action("generation-1", can_create=True), "continue")
            self.assertEqual(session.task["intake"], 1.0)
            # Codex's rollout of the thread is enough on its own
            session.meta["tasks"].append({"index": 2, "key": "generation-2", "thread_id": "t2", "intake_sent": 2.0})
            self.assertEqual(session.task_action("generation-2", can_create=True), "restart")
            rollout = session.home / "sessions" / "2026" / "12" / "12" / "rollout-2026-12-12T00-00-00-t2.jsonl"
            rollout.parent.mkdir(parents=True)
            rollout.write_text("{}\n")
            self.assertEqual(session.task_action("generation-2", can_create=True), "continue")


class DeliveryTest(unittest.TestCase):
    def run_with(self, tmp, status, commands):
        session = headless.Session(config(tmp), IDENTITY)
        session.create(Collected())
        session.meta["tasks"].append({"index": 1, "key": "k", "thread_id": "t1"})
        ledger = session.home / "pro_contract" / "ledger_1.sqlite"
        ledger.parent.mkdir()
        with headless.sqlite3.connect(ledger) as db:
            db.execute("CREATE TABLE events (seq INTEGER, contract_id TEXT, command_json TEXT)")
            for seq, (contract, command) in enumerate(commands, start=1):
                db.execute("INSERT INTO events VALUES (?, ?, ?)", (seq, contract, json.dumps({"command": command})))
        run = headless.Run.__new__(headless.Run)
        run.session, run.thread_id, run.status = session, "t1", status
        run.config = config(tmp)
        return run

    def test_only_an_assessment_of_what_this_request_handed_off_is_deliverable(self):
        propose = ("t1.1", {"type": "propose", "subject_hash": "s2"})
        unfavourable = {"contract_id": "t1.1", "phase": "not_verified", "class": "reviewer_unable"}
        history = [("t1.1", {"type": "issue"}), ("t1.1", {"type": "propose", "subject_hash": "s1"}),
                   ("t1.1", {"type": "defeat"}), propose]
        with tempfile.TemporaryDirectory() as tmp:
            run = self.run_with(tmp, unfavourable, history)
            # the last proposal, made after the request, is what was assessed, whatever the lane's judgment of it
            self.assertIsNone(run.deliverable({"ledger_seq": 3}))
            self.assertEqual(run.last_proposal(), ("s2", 4))
            # a proposal from before the request assessed earlier work, not what this request hands off
            self.assertIsNotNone(run.deliverable({"ledger_seq": 4}))
        recovery_blocked = {"contract_id": "t1.1", "phase": "not_verified", "class": "infrastructure"}
        for status, commands in (({"contract_id": None, "phase": "not_verified"}, [propose]),
                                 ({"contract_id": "other.1", "phase": "supported"}, [propose]),
                                 ({"contract_id": "t1.1", "phase": "working"}, [propose]),
                                 (recovery_blocked, [propose]),
                                 (unfavourable, [("t1.1", {"type": "issue"})])):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                self.assertIsNotNone(self.run_with(tmp, status, commands).deliverable({"ledger_seq": 0}))

    def test_a_new_tasks_intake_states_that_delivery_is_the_hosts_later_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = self.run_with(tmp, {}, [])
            intake = run.intake("Improve the solver.")
        self.assertTrue(intake.endswith("Improve the solver."))
        self.assertIn("`submit_candidate`", intake)
        self.assertIn("after ProContract has assessed", intake)


class UsageTest(unittest.TestCase):
    def test_each_threads_totals_are_reported_once_across_processes(self):
        def token_count(totals):
            return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": totals[0], "cached_input_tokens": totals[1],
                                      "output_tokens": totals[2], "reasoning_output_tokens": 0}}}}) + "\n"

        with tempfile.TemporaryDirectory() as tmp:
            session = headless.Session(config(tmp), IDENTITY)
            session.create(Collected())
            session.meta["tasks"].append({"index": 1, "thread_id": "root"})
            logs = session.home / "sessions"
            logs.mkdir()
            root = logs / "rollout-root.jsonl"
            worker = logs / "rollout-worker.jsonl"
            root.write_text(json.dumps({"type": "session_meta", "payload": {"id": "root", "source": "cli"}}) + "\n"
                            + token_count((100, 40, 10)))
            worker.write_text(json.dumps({"type": "session_meta", "payload": {"id": "w", "source": {"internal": "x"}}})
                              + "\n" + token_count((50, 0, 5)) + token_count((80, 20, 9)))
            first = Collected()
            headless.UsageScanner(session, first).scan()
            # a later process of the same session reads every log from the start, and the root thread grew
            with root.open("a") as log:
                log.write(token_count((160, 60, 12)))
            later = Collected()
            headless.UsageScanner(session, later).scan()

        by_thread = {(event["thread_id"], event["role"]): event for event in first.of("usage")}
        self.assertEqual(by_thread[("root", "executor")]["input_tokens"], 100)
        self.assertEqual(by_thread[("w", "internal")]["output_tokens"], 9)
        self.assertEqual(by_thread[("w", "internal")]["responses"], 2)
        self.assertEqual([(event["thread_id"], event["input_tokens"], event["output_tokens"], event["responses"])
                          for event in later.of("usage")], [("root", 60, 2, 1)])
        self.assertEqual(session.meta["usage"]["total"]["input_tokens"], 240)


class Upstream(http.server.BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).calls.append((self.headers.get("Authorization"), body))
        name = body["params"]["name"] if body.get("method") == "tools/call" else None
        if name == "submit_candidate":
            text = json.dumps({"status": "still_running", "job_id": "job-7"})
        elif name == "wait_job":
            text = f"committed {body['params']['arguments']['job_id']}"
        else:
            text = "ok"
        data = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": {"content": [{"type": "text", "text": text}],
                                                                              "isError": False}})
        payload = f"event: message\ndata: {data}\n\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ProxyTest(unittest.TestCase):
    def setUp(self):
        Upstream.calls = []
        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.upstream.server_address[1]}/mcp"
        self.tmp = tempfile.TemporaryDirectory()
        self.session = headless.Session(config(self.tmp.name), IDENTITY)
        self.session.create(Collected())
        self.session.meta["tasks"].append({"index": 1, "thread_id": "t", "delivery": None})
        self.events = Collected()
        self.deliveries = headless.Deliveries(self.session, self.events, {"submit_candidate"}, "candidate")
        self.proxy = headless.McpProxy(self.url, "upstream-token", self.deliveries, 10)
        self.proxy.start()

    def tearDown(self):
        self.proxy.stop()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def post(self, body, token=None):
        import http.client
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.server_address[1], timeout=10)
        data = json.dumps(body).encode()
        connection.request("POST", "/mcp", body=data, headers={
            "Authorization": f"Bearer {token or self.proxy.token}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", "Content-Length": str(len(data))})
        try:
            response = connection.getresponse()
            return response.status, response.read().decode()
        finally:
            connection.close()

    def test_a_submit_is_recorded_not_forwarded_and_other_calls_reach_the_host_with_its_token(self):
        status, text = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "submit_candidate", "arguments": {"candidate": "c1"}}})
        self.assertEqual(status, 200)
        self.assertIn("Delivery request 1 is recorded", text)
        self.assertEqual(Upstream.calls, [])
        self.assertEqual(self.session.task["delivery"]["state"], "requested")
        self.assertEqual(self.session.task["delivery"]["arguments"], {"candidate": "c1"})

        status, text = self.post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": "run_train", "arguments": {}}})
        self.assertEqual(status, 200)
        self.assertIn("ok", text)
        self.assertEqual([auth for auth, _ in Upstream.calls], ["Bearer upstream-token"])

    def test_a_request_for_no_directory_or_one_the_capture_leaves_out_is_refused_at_once(self):
        for candidate in (".", "../elsewhere", "target/candidate"):
            with self.subTest(candidate=candidate):
                status, text = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "submit_candidate", "arguments": {"candidate": candidate}}})
                self.assertEqual(status, 200)
                self.assertIn("not recorded", text)
                self.assertIn('"isError": true', text)
        self.assertIsNone(self.session.task["delivery"])
        self.assertEqual(Upstream.calls, [])

    def test_a_caller_without_the_proxys_token_is_refused(self):
        status, _ = self.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(Upstream.calls, [])

    def test_a_still_running_delivery_is_followed_on_its_job_id_never_submitted_twice(self):
        self.deliveries.record("submit_candidate", {"candidate": "c1"})
        os.environ["TOKEN"] = "upstream-token"
        run = headless.Run.__new__(headless.Run)
        run.config, run.session, run.emit, run.deliveries = config(self.tmp.name, mcp={
            "url": self.url, "bearer_token_env": "TOKEN", "tool_timeout_seconds": 5,
            "submit_tools": ["submit_candidate"], "candidate_argument": "candidate", "wait_tool": "wait_job"}), \
            self.session, self.events, self.deliveries
        run.status, run.stop, run.thread_id = {"phase": "supported", "resting": True}, threading.Event(), "t"
        # the lane recorded a verification of this subject under the task's Contract
        ledger = self.session.home / "pro_contract" / "ledger_1.sqlite"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with headless.sqlite3.connect(ledger) as db:
            db.execute("CREATE TABLE experiment_events (seq INTEGER, kind TEXT, event_json TEXT)")
            db.execute("INSERT INTO experiment_events VALUES (1, 'verification', ?)", (json.dumps(
                {"kind": "verification", "body": {"contract_id": "t.1", "subject_hash": "subject-1"}}),))

        delivery = run.forward("subject-1", ".procodex/deliveries/task1-request1/c1")

        self.assertEqual(delivery["state"], "accepted")
        self.assertEqual(delivery["message"], "committed job-7")
        names = [body["params"]["name"] for _, body in Upstream.calls]
        self.assertEqual(names, ["submit_candidate", "wait_job"])
        self.assertEqual([event["state"] for event in self.events.of("delivery")],
                         ["requested", "forwarding", "pending", "accepted"])
        # what was forwarded is recorded with the subject the lane assessed, and the host reads the frozen copy
        self.assertEqual(self.events.of("delivery")[1]["subject"], "subject-1")
        self.assertTrue(self.events.of("delivery")[1]["verified"])
        # a subject the lane only captured, checking and reviewing nothing, is delivered as unverified
        self.assertFalse(run.verified("subject-2"))
        self.assertEqual(Upstream.calls[0][1]["params"]["arguments"]["candidate"], ".procodex/deliveries/task1-request1/c1")
        self.assertEqual(delivery["arguments"], {"candidate": "c1"})


class LocalContainerTest(unittest.TestCase):
    def test_only_the_check_pipelines_own_run_is_accepted(self):
        run = headless.parse_run(["--rm", "--name", "pro-contract-check-1", "--network", "none", "--cap-drop", "ALL",
                                  "--security-opt", "no-new-privileges", "--user", "10002:10002",
                                  "-v", "/w/candidate:/candidate:ro", "-v", "/w/pipeline:/pc:ro",
                                  "--mount", "type=bind,src=/in/x,dst=/inputs/x,readonly",
                                  "--entrypoint", "bash", "sha256:abc", "/pc/pipeline.sh"])
        self.assertEqual(run["user"], (10002, 10002))
        self.assertEqual(run["mounts"], [("/w/candidate", "/candidate"), ("/w/pipeline", "/pc"), ("/in/x", "/inputs/x")])
        self.assertEqual((run["entrypoint"], run["command"]), ("bash", ["/pc/pipeline.sh"]))
        for refused in (["--name", "n", "--network", "host", "--entrypoint", "bash", "img"],
                        ["--name", "n", "-v", "/a:/b", "--entrypoint", "bash", "img"],
                        ["--name", "n", "-v", "/a:/etc:ro", "--entrypoint", "bash", "img"],
                        ["--name", "n", "--privileged", "--entrypoint", "bash", "img"]):
            with self.subTest(refused=refused), self.assertRaises(ValueError):
                headless.parse_run(refused)


if __name__ == "__main__":
    unittest.main()
