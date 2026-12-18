"""scripts/transcript.py turns a worker.log into a turn-by-turn transcript."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402

SCRIPT = ROOT / "scripts" / "transcript.py"
FIXTURES = ROOT / "tests" / "fixtures" / "worker-logs"


def load_module():
    spec = importlib.util.spec_from_file_location("transcript", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tr = load_module()

BASE_SPEC = "You are a worker. Write alpha.txt containing: it's ready.\nHard rules: nothing else."


def event(kind: str, session: str, **part) -> str:
    return json.dumps({"type": kind, "sessionID": session, "part": part})


def attempt_events(session: str, *, reason: str, text: str) -> list[str]:
    return [
        event("step_start", session),
        event("text", session, text=text, time={"start": 1, "end": 2}),
        event("tool_use", session, tool="bash", callID="c1",
              state={"status": "completed", "input": {"command": "ls"}, "output": "[ringer.py] attempt 9 exited rc=0\nok",
                     "metadata": {"exit": 0}}),
        event("step_finish", session, reason=reason, tokens={"input": 60, "output": 40} if reason == "stop" else {"input": 30, "output": 20}),
    ]


class RetryLogBuilder:
    """Writes a worker.log the way ringer.py does, retries included."""

    def __init__(self, path: Path, engine: str = "opencode", echo_spec: bool = False) -> None:
        self.path = path
        self.spec = BASE_SPEC
        self.engine = engine
        self.echo_spec = echo_spec

    def attempt(self, n: int, events: list[str], rc: int, check_output: str = "") -> None:
        cmd = ringer.shell_command_for_display(["/opt/ringer/engines/opencode-sandboxed.sh", "/tmp/task", "run",
                                                 "-m", "openrouter/vendor/model", "--format", "json", self.spec])
        ringer.append_text(
            self.path,
            f"[ringer.py] attempt {n} started 2026-12-17T00:00:0{n}+00:00\n"
            f"[ringer.py] engine: {self.engine}\n"
            f"[ringer.py] command: {ringer.redact_secrets(cmd)} < /dev/null\n",
        )
        if self.echo_spec:  # codex exec echoes the prompt into its output
            ringer.append_text(self.path, f"user\n{self.spec}\n")
        ringer.append_text(self.path, "\n".join(events) + "\n")
        ringer.append_text(self.path, f"[ringer.py] attempt {n} exited rc={rc}\n")
        if rc != 0:
            context = ringer.build_failure_context(self.path, check_output)
            self.spec = f"{BASE_SPEC}\n\nPrevious attempt failed: {context}. Fix it."


class FixtureTests(unittest.TestCase):
    def test_happy_opencode_log(self) -> None:
        t = tr.parse_transcript_file(FIXTURES / "happy.opencode.worker-log.txt")
        self.assertEqual("opencode", t["engine"])
        self.assertEqual("success", t["status"])
        self.assertEqual(1, len(t["attempts"]))
        a = t["attempts"][0]
        self.assertEqual(0, a["rc"])
        self.assertEqual("orchestrator", a["turns"][0]["role"])
        self.assertIn("Create alpha.txt", a["turns"][0]["text"])
        kinds = [turn["kind"] for turn in a["turns"][1:]]
        self.assertIn("tool", kinds)
        self.assertEqual(14342, t["tokens_total"])  # input+output summed over every step
        self.assertEqual([], t["parse_warnings"])

    def test_mock_engine_plain_text(self) -> None:
        t = tr.parse_transcript_file(FIXTURES / "mock.plainfile.worker-log.txt")
        self.assertEqual("mock", t["engine"])
        a = t["attempts"][0]
        self.assertEqual("success", a["outcome"])
        self.assertIn("Ringer's spawn/check/log loop", a["turns"][0]["text"])
        self.assertEqual("mock-worker: wrote 1 file(s): alpha.txt", a["turns"][1]["text"])


class RetryTrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "worker.log"
        b = RetryLogBuilder(self.log)
        b.attempt(1, attempt_events("ses_one", reason="tool-calls", text="first try"), 1,
                  "CHECK FAIL: missing alpha.txt; it's not there")
        b.attempt(2, attempt_events("ses_two", reason="tool-calls", text="second try"), 1,
                  "CHECK FAIL: wrong content in Config(user='bob', password='hunter2') and api_key: \"it's\"")
        b.attempt(3, attempt_events("ses_three", reason="stop", text="third try"), 0)
        self.text = self.log.read_text(encoding="utf-8")

    def test_fixture_went_through_redaction(self) -> None:
        # redact_secrets can match across shlex's '"'"' escape and break the
        # command's quote parity; the parser must not depend on it.
        self.assertIn("[REDACTED]", self.text)

    def test_embedded_markers_really_are_at_line_start(self) -> None:
        # Guard on the fixture itself: the retry spec reproduces earlier
        # attempt markers at the start of physical lines.
        self.assertGreater(self.text.count("\n[ringer.py] attempt 2 started"), 1)
        self.assertGreater(self.text.count("\n[ringer.py] attempt 1 exited rc=1"), 1)

    def test_only_real_attempts_are_segmented(self) -> None:
        t = tr.parse_transcript(self.text)
        self.assertEqual([1, 2, 3], [a["n"] for a in t["attempts"]])
        self.assertEqual([1, 1, 0], [a["rc"] for a in t["attempts"]])
        self.assertEqual(["failed", "failed", "success"], [a["outcome"] for a in t["attempts"]])
        self.assertEqual(["ses_one", "ses_two", "ses_three"], t["sessions"])
        self.assertEqual("success", t["status"])
        self.assertEqual(200, t["tokens_total"])
        self.assertEqual([], t["parse_warnings"])

    def test_each_attempt_has_only_its_own_events(self) -> None:
        t = tr.parse_transcript(self.text)
        for attempt, word in zip(t["attempts"], ["first", "second", "third"]):
            texts = [turn["text"] for turn in attempt["turns"] if turn["kind"] == "text"]
            self.assertEqual([f"{word} try"], texts)

    def test_orchestrator_turns(self) -> None:
        t = tr.parse_transcript(self.text)
        first, second, third = (a["turns"][0] for a in t["attempts"])
        self.assertEqual(("spec", BASE_SPEC), (first["kind"], first["text"]))
        self.assertEqual("retry_reply", second["kind"])
        self.assertTrue(second["text"].startswith("Previous attempt failed:"))
        self.assertIn("CHECK FAIL: missing alpha.txt", second["text"])
        self.assertIn("CHECK FAIL: wrong content", third["text"])

    def test_truncated_log_is_running_not_crash(self) -> None:
        cut = self.text.rindex("[ringer.py] attempt 3 exited")
        t = tr.parse_transcript(self.text[:cut])
        self.assertEqual("running", t["attempts"][-1]["outcome"])
        mid = self.text.rindex("< /dev/null") - 20
        t = tr.parse_transcript(self.text[:mid])
        self.assertEqual(3, len(t["attempts"]))
        self.assertEqual("running", t["status"])


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "worker.log"

    def test_codex_echo_of_retry_spec_does_not_split_attempts(self) -> None:
        b = RetryLogBuilder(self.log, engine="codex", echo_spec=True)
        for n, rc in ((1, 1), (2, 1), (3, 0)):
            b.attempt(n, [f"codex said try {n}"], rc, f"CHECK FAIL {n}")
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        self.assertEqual([1, 2, 3], [a["n"] for a in t["attempts"]])
        self.assertEqual("success", t["status"])
        last = t["attempts"][-1]["turns"][-1]["text"]
        self.assertTrue(last.endswith("codex said try 3"), last)

    def test_silent_redacted_retry_does_not_show_embedded_events(self) -> None:
        b = RetryLogBuilder(self.log)
        b.attempt(1, attempt_events("ses_one", reason="tool-calls", text="first try"), 1,
                  "Config(user='bob', password='hunter2') it's broken")
        b.attempt(2, [], 1, "Config(user='bob', password='hunter2') still")
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        self.assertEqual([1, 2], [a["n"] for a in t["attempts"]])
        second = t["attempts"][1]
        self.assertEqual(1, second["rc"])
        self.assertEqual(["orchestrator"], [turn["role"] for turn in second["turns"]])

    def test_ndjson_detected_by_content_not_engine_name(self) -> None:
        b = RetryLogBuilder(self.log, engine="or-free")
        b.attempt(1, attempt_events("ses_x", reason="stop", text="hello"), 0)
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        kinds = [turn["kind"] for turn in t["attempts"][0]["turns"]]
        self.assertIn("tool", kinds)

    def test_spawn_failure_is_failed_not_running(self) -> None:
        self.log.write_text(
            "[ringer.py] attempt 1 started 2026-12-17T00:00:01+00:00\n"
            "[ringer.py] engine: opencode\n"
            "[ringer.py] command: /missing/bin run 'spec' < /dev/null\n"
            "[ringer.py] worker spawn failed: [Errno 2] No such file or directory\n"
            "[ringer.py] engine spawn failure (rc=127, no tokens): the worker binary never ran.\n",
            encoding="utf-8",
        )
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        self.assertEqual("spawn_failed", t["status"])
        notes = [turn["text"] for turn in t["attempts"][0]["turns"] if turn["role"] == "ringer"]
        self.assertTrue(any("spawn failed" in n for n in notes))

    def test_log_without_attempts_is_not_started(self) -> None:
        text = "[ringer.py] engine 'x' already hit a spawn failure this run — not spawning this task.\n"
        t = tr.parse_transcript(text)
        self.assertEqual("never_ran", t["status"])
        self.assertEqual([], t["attempts"])
        self.assertIn("already hit a spawn failure", t["notes"][0])

    def test_plain_output_with_a_stray_json_line_stays_plain(self) -> None:
        b = RetryLogBuilder(self.log, engine="codex")
        b.attempt(1, ["working", '{"type": "module", "name": "app"}', "All tests pass, wrote report.md"], 0)
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        text = " ".join(turn.get("text", "") for turn in t["attempts"][0]["turns"][1:])
        self.assertIn("All tests pass", text)
        self.assertIn('"module"', text)

    def test_non_json_lines_in_ndjson_output_are_kept(self) -> None:
        b = RetryLogBuilder(self.log)
        b.attempt(1, attempt_events("ses_x", reason="stop", text="hi") + ["opencode: warning on stderr"], 0)
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        texts = [turn.get("text") for turn in t["attempts"][0]["turns"]]
        self.assertIn("opencode: warning on stderr", texts)

    def test_notes_before_first_attempt_are_kept(self) -> None:
        self.log.write_text("[ringer.py] steering: profile loaded\n", encoding="utf-8")
        b = RetryLogBuilder(self.log)
        b.attempt(1, attempt_events("ses_x", reason="stop", text="hi"), 0)
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        self.assertEqual(["[ringer.py] steering: profile loaded"], t["notes"])

    def test_float_token_counts_are_summed(self) -> None:
        b = RetryLogBuilder(self.log)
        b.attempt(1, [event("step_finish", "s", reason="stop", tokens={"input": 10.0, "output": 5})], 0)
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        self.assertEqual(15, t["tokens_total"])

    def test_ringer_notes_are_kept(self) -> None:
        b = RetryLogBuilder(self.log)
        b.attempt(1, attempt_events("ses_x", reason="tool-calls", text="slow")
                  + ["", "[ringer.py] worker timed out after 60s"], 1)
        ringer.append_text(self.log, "[ringer.py] engine-down detected (quota); marking engine 'opencode' down\n")
        t = tr.parse_transcript(self.log.read_text(encoding="utf-8"))
        notes = [turn["text"] for turn in t["attempts"][0]["turns"] if turn["role"] == "ringer"]
        self.assertEqual(2, len(notes), notes)
        self.assertIn("timed out", notes[0])
        self.assertIn("engine-down", notes[1])


class CliTests(unittest.TestCase):
    def test_text_and_json_output(self) -> None:
        for args, needle in ((["--json"], '"engine": "opencode"'), ([], "attempt 1")):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = tr.main([str(FIXTURES / "happy.opencode.worker-log.txt"), *args])
            self.assertEqual(0, code)
            self.assertIn(needle, buf.getvalue())

    def test_missing_file_fails(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = tr.main([str(FIXTURES / "nope.log")])
        self.assertEqual(1, code)


if __name__ == "__main__":
    unittest.main()
