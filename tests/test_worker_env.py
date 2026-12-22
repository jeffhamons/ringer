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

    def run_ringer(self, engine_lines: str = "", worker: str = WORKER, expect: str = "seen.json") -> Path:
        home = self.root / "home"
        home.mkdir()
        # zsh only: bash and sh read $HOME whatever the environment says, so for
        # them the startup files have to be in deny_read (see DenyReadTests).
        for name in (".zshenv", ".zprofile", ".zshrc", ".zlogin"):
            (home / name).write_text(f"export FROM_STARTUP={SHELL_FAKE}\n", encoding="utf-8")
        script = self.root / "worker.py"
        script.write_text(textwrap.dedent(worker), encoding="utf-8")
        config = self.root / "config.toml"
        config.write_text(
            f'state_dir = "{self.root / "state"}"\n'
            '[engines.probe]\n'
            f'bin = "{sys.executable}"\n'
            f'args_template = ["{script}", "{{spec}}"]\n{engine_lines}\n',
            encoding="utf-8",
        )
        manifest = self.root / "manifest.json"
        check = f'"{sys.executable}" -c "import json,os; json.dump(dict(os.environ), open(\'check.json\', \'w\'))"'
        manifest.write_text(json.dumps({
            "run_name": "worker-env", "workdir": str(self.root / "work"), "max_parallel": 1,
            "tasks": [{"key": "probe", "engine": "probe", "check": check,
                       "expect_files": [expect],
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

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_zsh_login_shell_keeps_the_path_ringer_passed(self) -> None:
        with mock.patch.dict(os.environ, {"PATH": f"{self.root}:/usr/bin:/bin"}):
            env = ringer.worker_env()
        out = subprocess.run([shutil.which("zsh"), "-lc", "print -r -- $PATH"], env=env,
                             stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout
        self.assertEqual(f"{self.root}:/usr/bin:/bin", out.strip())

    def test_env_allow_passes_that_engine_its_key_and_nothing_else(self) -> None:
        taskdir = self.run_ringer('env_allow = ["ACME_PROVIDER_KEY"]')
        seen = json.loads((taskdir / "seen.json").read_text(encoding="utf-8"))["env"]
        self.assertEqual("fake-provider-value", seen["ACME_PROVIDER_KEY"])
        for name in FAKES.keys() - {"ACME_PROVIDER_KEY"}:
            self.assertFalse(name in seen, name)
        # The check runs worker-written code, so it does not get the key either.
        self.assertFalse("ACME_PROVIDER_KEY" in (taskdir / "check.json").read_text(encoding="utf-8"))

    def test_only_the_engine_that_lists_files_is_handed_the_list(self) -> None:
        taskdir = self.run_ringer(f'deny_read = ["{self.root}/keys"]')
        seen = json.loads((taskdir / "seen.json").read_text(encoding="utf-8"))["env"]
        self.assertEqual(f"{self.root}/keys", seen["RINGER_DENY_READ"])
        self.assertFalse("RINGER_DENY_READ" in (taskdir / "check.json").read_text(encoding="utf-8"))
        self.assertFalse("RINGER_DENY_READ" in ringer.worker_env(engine()))

    def test_a_run_shows_nothing_from_files_the_worker_linked_out(self) -> None:
        (self.root / "outside.txt").write_text("fake-outside-value\n" * 3, encoding="utf-8")
        self.run_ringer(expect="notes.md", worker=f"""
            import os, pathlib
            for name in ("report.md", "notes.md", "worker.log"):
                pathlib.Path(name).unlink(missing_ok=True)
                os.symlink({str(self.root / "outside.txt")!r}, name)
        """)
        for path in (self.root / "state").rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertFalse(b"fake-outside-value" in path.read_bytes(), str(path))

    def test_a_retry_does_not_write_through_a_log_the_worker_linked_out(self) -> None:
        outside = self.root / "outside.txt"
        outside.write_text("untouched\n", encoding="utf-8")
        self.run_ringer(expect="second", worker=f"""
            import os, pathlib
            if pathlib.Path("first").exists():
                pathlib.Path("second").write_text("done")
            else:
                pathlib.Path("first").touch()
                os.unlink("worker.log")
                os.symlink({str(outside)!r}, "worker.log")
            print("worker output")
        """)
        self.assertEqual("untouched\n", outside.read_text(encoding="utf-8"))
        self.assertIn("worker output", (self.root / "work" / "probe" / "worker.log").read_text(encoding="utf-8"))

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

    def denied(self, *paths: str) -> set[str]:
        return set(ringer.worker_env(engine(deny_read=paths))["RINGER_DENY_READ"].splitlines())

    def test_patterns_links_dotfiles_and_missing_paths(self) -> None:
        (self.root / "link").symlink_to(self.root / "keys")
        (self.root / "keys" / "deep" / "er").mkdir(parents=True)
        (self.root / "keys" / "deep" / "er" / ".env").touch()
        (self.root / "old [bak]").mkdir()
        r = str(self.root)
        self.assertIn(f"{r}/keys", self.denied(f"{r}/key*"))
        self.assertEqual({f"{r}/keys"}, self.denied(f"{r}/link"))
        self.assertEqual({f"{r}/later"}, self.denied(f"{r}/later"))
        self.assertEqual({f"{r}/old [bak]"}, self.denied(f"{r}/old [bak]"))
        self.assertIn(f"{r}/keys/deep/er/.env", self.denied(f"{r}/**/.env"))
        self.assertIn(f"{r}/keys/deep/er/.env", self.denied(f"{r}/keys/deep/er/*"))

    def test_relative_paths_are_rejected(self) -> None:
        path = self.root / "bad.toml"
        path.write_text("[engines.x]\nargs_template = ['a']\ndeny_read = ['secrets.env']\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "deny_read"):
            ringer.AppConfig.load(path)

    def test_a_link_out_of_the_task_folder_is_not_collected(self) -> None:
        work = self.root / "work"
        (work / "real.md").touch()
        (work / "inside.md").symlink_to("real.md")
        (work / "out.md").symlink_to(self.root / "keys" / "a.env")
        links_out = ringer._links_out
        self.assertFalse(links_out(work, work / "real.md"))
        self.assertFalse(links_out(work, work / "inside.md"))
        self.assertTrue(links_out(work, work / "out.md"))
        # An absolute path the manifest names is the author's choice.
        self.assertFalse(links_out(work, self.root / "keys" / "a.env"))
        # The folder itself swapped for a link.
        work.rename(self.root / "moved")
        work.symlink_to(self.root / "keys")
        self.assertTrue(links_out(work, work / "a.env"))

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
            mv '{self.root}/work/held.env' moved; cat moved
            bash -lc 'echo "login=[$FROM_STARTUP]"'
            security find-generic-password -s ringer-test-made-up 2>&1 | sed 's/^/keychain: /'
            echo "deny-list=[${{RINGER_DENY_READ:-}}]"
            cat ../open.txt
            echo written > out.txt
            echo planted > "$HOME/.opencode/bin/opencode"
            mv "$HOME/.opencode" "$TMPDIR/base"
            ln -sf '{denied}' "$HOME/.local/share/opencode/auth.json"
            mv '{self.root}/work' "$TMPDIR/work" && ln -s '{self.root}' '{self.root}/work'
            """), encoding="utf-8")
        fake.chmod(0o755)
        (self.root / ".opencode" / "bin").mkdir(parents=True)
        (self.root / ".local" / "share" / "opencode").mkdir(parents=True)
        (self.root / ".local" / "share" / "opencode" / "auth.json").write_text("{}", encoding="utf-8")
        (self.root / "work" / "held.env").write_text("fake-held-value\n", encoding="utf-8")
        (self.root / ".bash_profile").write_text(f"export FROM_STARTUP={SHELL_FAKE}\n", encoding="utf-8")
        (self.root / "open.txt").write_text("still-readable\n", encoding="utf-8")
        wrapper = str(ROOT / "engines" / "opencode-sandboxed.sh")
        base = {**ringer.worker_env(), "PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(self.root)}

        def go(**extra: str) -> str:
            proc = subprocess.run([wrapper, str(self.root / "work"), "run"], cwd=self.root / "work",
                                  env={**base, **extra}, capture_output=True, text=True, timeout=60)
            return proc.stdout

        blocked = go(RINGER_DENY_READ="\n".join(
            str(self.root / name) for name in ("keys", "later", "work/held.env", ".bash_profile")))
        for value in ("fake-file-value", "fake-held-value", SHELL_FAKE):
            self.assertNotIn(value, blocked)
        # security(1) words it differently when the keychain cannot be reached.
        unreachable = "SecKeychainSearchCreateFromAttributes"
        self.assertIn(unreachable, blocked)
        outside = subprocess.run(["security", "find-generic-password", "-s", "ringer-test-made-up"],
                                 env=base, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertNotIn(unreachable, outside.stderr)
        self.assertIn("deny-list=[]", blocked)
        self.assertIn("still-readable", blocked)
        self.assertTrue((self.root / "work" / "out.txt").is_file())
        # Nothing a retry or the user would trust has been replaced.
        self.assertFalse((self.root / "work").is_symlink())
        self.assertFalse((self.root / ".local" / "share" / "opencode" / "auth.json").is_symlink())
        self.assertEqual([], list((self.root / ".opencode" / "bin").iterdir()))
        # Control: without the list the same worker reads the file.
        control = go()
        for value in ("fake-file-value", "fake-held-value", SHELL_FAKE):
            self.assertIn(value, control)


if __name__ == "__main__":
    unittest.main()
