"""Workers and checks start from an allow-listed environment, not the caller's.

Every credential here is made up. The runs start from a made-up environment too,
never from os.environ, and assertions report names only: a failing test must not
print the real credentials of whoever runs the suite.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ringer  # noqa: E402

FAKES = {
    "SUPABASE_SERVICE_ROLE_KEY": "fake-database-value",
    "GITHUB_PERSONAL_ACCESS_TOKEN": "fake-github-value",
    "ACME_PROVIDER_KEY": "fake-provider-value",
    # A name nobody has thought of yet: blocked without anyone listing it.
    "ADDED_NEXT_MONTH": "fake-future-value",
}
SHELL_FAKE = "fake-from-shell-startup-file"

# Records what a worker can see: its own environment, then what each kind of
# new shell would hand it.
WORKER = """
import json, os, shutil, subprocess, sys
seen = {"env": dict(os.environ)}
for shell in ("zsh", "bash", "sh"):
    if shutil.which(shell):
        for flags in ("-c", "-lc", "-ic", "-lic"):
            r = subprocess.run([shell, flags, "env"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True)
            seen[f"{shell} {flags}"] = r.stdout
open("seen.json", "w").write(json.dumps(seen))
"""


def engine(**overrides) -> ringer.EngineConfig:
    values = dict(name="e", bin="e", args_template=("{spec}",), full_access_args=(), sandbox_args=())
    return ringer.EngineConfig(**{**values, **overrides})


class WorkerEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_ringer(self, engine_lines: str = "") -> Path:
        home = self.root / "home"
        home.mkdir()
        for name in (".zshenv", ".zprofile", ".zshrc", ".zlogin"):
            (home / name).write_text(f"export FROM_STARTUP={SHELL_FAKE}\n", encoding="utf-8")
        worker = self.root / "worker.py"
        worker.write_text(textwrap.dedent(WORKER), encoding="utf-8")
        config = self.root / "config.toml"
        config.write_text(
            f'state_dir = "{self.root / "state"}"\n'
            '[engines.probe]\n'
            f'bin = "{sys.executable}"\n'
            f'args_template = ["{worker}", "{{spec}}"]\n{engine_lines}\n',
            encoding="utf-8",
        )
        manifest = self.root / "manifest.json"
        check = f'"{sys.executable}" -c "import json,os; json.dump(dict(os.environ), open(\'check.json\', \'w\'))"'
        manifest.write_text(json.dumps({
            "run_name": "worker-env", "workdir": str(self.root / "work"), "max_parallel": 1,
            "tasks": [{"key": "probe", "engine": "probe", "check": check,
                       "expect_files": ["seen.json"],
                       "spec": "Record which environment variable names this worker can see, "
                               "in its own process and in each new shell it starts."}],
        }), encoding="utf-8")
        env = {**FAKES, "PATH": os.environ["PATH"], "HOME": str(home),
               "RINGER_HOME": str(self.root / "state"),
               "XDG_CONFIG_HOME": str(self.root / "xdg"), "RINGER_NO_SELF_UPDATE": "1"}
        proc = subprocess.run(
            [sys.executable, "ringer.py", "run", str(manifest), "--config", str(config),
             "--no-dashboard", "--identity", "env-test"],
            cwd=ROOT, env=env, text=True, capture_output=True, timeout=120,
        )
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        return self.root / "work" / "probe"

    def test_worker_and_check_see_no_caller_secret(self) -> None:
        taskdir = self.run_ringer()
        for name in ("seen.json", "check.json"):
            text = (taskdir / name).read_text(encoding="utf-8")
            for fake in (*FAKES, *FAKES.values(), SHELL_FAKE):
                with self.subTest(file=name, fake=fake):
                    self.assertFalse(fake in text, "visible to the worker or its check")
        seen = json.loads((taskdir / "seen.json").read_text(encoding="utf-8"))["env"]
        self.assertEqual(str(self.root / "home"), seen["HOME"])
        self.assertEqual(os.environ["PATH"], seen["PATH"])

    def test_env_allow_passes_that_engine_its_key_and_nothing_else(self) -> None:
        taskdir = self.run_ringer('env_allow = ["ACME_PROVIDER_KEY"]')
        seen = json.loads((taskdir / "seen.json").read_text(encoding="utf-8"))["env"]
        self.assertEqual("fake-provider-value", seen["ACME_PROVIDER_KEY"])
        for name in FAKES.keys() - {"ACME_PROVIDER_KEY"}:
            self.assertFalse(name in seen, name)
        # The check runs worker-written code, so it does not get the key either.
        self.assertFalse("ACME_PROVIDER_KEY" in (taskdir / "check.json").read_text(encoding="utf-8"))

    def test_env_allow_must_be_exact_variable_names(self) -> None:
        for bad in ('"*"', '"ACME_*"', '""', '"A=B"', "3"):
            with self.subTest(bad=bad):
                path = self.root / "bad.toml"
                path.write_text(f"[engines.x]\nargs_template = ['a']\nenv_allow = [{bad}]\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "env_allow"):
                    ringer.AppConfig.load(path)

    def test_codex_metadata_calls_use_the_same_environment(self) -> None:
        with mock.patch.dict(os.environ, {**FAKES, "PATH": "/usr/bin"}, clear=True), \
                mock.patch.object(ringer.subprocess, "run") as run, \
                mock.patch.object(ringer.subprocess, "Popen", side_effect=OSError) as popen:
            ringer.codex_route_process(engine(), self.root, "x")
            with self.assertRaises(OSError):
                ringer.native_codex_model_list(engine(), self.root)
        for call in (run, popen):
            passed = call.call_args.kwargs["env"]
            self.assertFalse(FAKES.keys() & passed.keys())
            self.assertTrue("PATH" in passed)
        self.assertTrue("RUST_LOG" in popen.call_args.kwargs["env"])


class DenyReadTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "keys").mkdir()
        (self.root / "keys" / "a.env").write_text("fake-file-value\n", encoding="utf-8")
        (self.root / "work").mkdir()

    def test_patterns_expand_links_resolve_and_missing_paths_stay_listed(self) -> None:
        (self.root / "link").symlink_to(self.root / "keys")
        env = ringer.worker_env(deny_read=(f"{self.root}/key*", f"{self.root}/link", f"{self.root}/later"))
        self.assertEqual({str(self.root / "keys"), str(self.root / "later")},
                         set(env["RINGER_DENY_READ"].splitlines()))
        self.assertFalse("RINGER_DENY_READ" in ringer.worker_env())

    def test_relative_paths_are_rejected(self) -> None:
        path = self.root / "bad.toml"
        path.write_text('worker_deny_read = ["secrets.env"]\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "worker_deny_read"):
            ringer.AppConfig.load(path)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "macOS Seatbelt only")
    def test_opencode_wrapper_blocks_denied_files_by_every_route(self) -> None:
        bindir = self.root / "bin"
        bindir.mkdir()
        denied = self.root / "keys" / "a.env"
        fake = bindir / "opencode"
        fake.write_text(textwrap.dedent(f"""\
            #!/bin/bash
            cat '{denied}'
            cp -c '{denied}' clone; cat clone
            ln '{denied}' hard; cat hard
            ln -s '{denied}' soft; cat soft
            echo "deny-list=[${{RINGER_DENY_READ:-}}]"
            cat ../open.txt
            echo written > out.txt
            """), encoding="utf-8")
        fake.chmod(0o755)
        (self.root / "open.txt").write_text("still-readable\n", encoding="utf-8")
        wrapper = str(ROOT / "engines" / "opencode-sandboxed.sh")
        base = {**ringer.worker_env(), "PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(self.root)}

        def go(**extra: str) -> str:
            proc = subprocess.run([wrapper, str(self.root / "work"), "run"], cwd=self.root / "work",
                                  env={**base, **extra}, capture_output=True, text=True, timeout=60)
            return proc.stdout

        blocked = go(RINGER_DENY_READ=f"{self.root / 'keys'}\n{self.root / 'later'}")
        self.assertNotIn("fake-file-value", blocked)
        self.assertIn("deny-list=[]", blocked)
        self.assertIn("still-readable", blocked)
        self.assertTrue((self.root / "work" / "out.txt").is_file())
        # Control: without the list the same worker reads the file.
        self.assertIn("fake-file-value", go())


if __name__ == "__main__":
    unittest.main()
