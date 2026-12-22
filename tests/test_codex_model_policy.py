#!/usr/bin/env python3
"""Codex routing selects the current Sol at launch and never downgrades."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ringer  # noqa: E402
from ringer import (  # noqa: E402
    AppConfig,
    ArtifactConfig,
    EngineConfig,
    EvalConfig,
    Manifest,
    lint_manifest,
    validate_manifest_engines,
)

SPEC = (
    "Create the requested artifact in the current working directory, keep the change scoped, "
    "and make the check command able to explain any failure clearly."
)
CHECK = (
    "test -s output.txt && grep -q 'ready' output.txt || "
    "{ echo 'FAIL: output.txt missing'; exit 1; }"
)


def make_manifest(root: str, **task_fields: object) -> Manifest:
    task = {
        "key": "one",
        "spec": SPEC,
        "check": CHECK,
        "expect_files": ["output.txt"],
        "verified": "output.txt exists and contains ready",
        **task_fields,
    }
    return Manifest.from_obj(
        {"run_name": "policy", "workdir": str(Path(root) / "work"), "tasks": [task]}
    )


def config_with_default(model_default: str) -> AppConfig:
    engine = codex_like(model_default=model_default)
    return synthetic_config(tempfile.gettempdir(), {"codex": engine})


def synthetic_config(root: str, engines: dict[str, EngineConfig]) -> AppConfig:
    base = Path(root)
    return AppConfig(
        path=None,
        identity_default=None,
        state_dir=base / "state",
        dashboard_port_base=8787,
        hud_port=8700,
        hud_app_path=None,
        allow_full_access=False,
        eval=EvalConfig(backend="jsonl", jsonl_path=base / "runs.jsonl"),
        engines=engines,
        artifact=ArtifactConfig(
            enabled=False,
            out_template=str(base / "live.html"),
            report_template=str(base / "report.html"),
            index_out=base / "index.html",
        ),
    )


CODEX_TEMPLATE = (
    "exec", "--skip-git-repo-check", "{access_args}", "{model_args}",
    "{engine_args}", "-C", "{taskdir}", "{spec}",
)


def with_codex_options(options, template=CODEX_TEMPLATE):
    return ("exec", *options, *template[1:])


def codex_like(name: str = "codex", template: tuple[str, ...] = CODEX_TEMPLATE, model_default: str = "latest-sol") -> EngineConfig:
    return EngineConfig(
        name=name,
        bin="/usr/local/bin/codex",
        args_template=template,
        full_access_args=("--dangerously-bypass-approvals-and-sandbox",),
        sandbox_args=("--sandbox", "workspace-write"),
        model_default=model_default,
    )


class CodexCommandPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def check(self, engine: EngineConfig, **task_fields: object) -> None:
        fields = {"engine": engine.name, **task_fields}
        validate_manifest_engines(
            make_manifest(self.root, **fields), synthetic_config(self.root, {engine.name: engine})
        )

    def test_standard_template_with_sol_passes(self) -> None:
        self.check(codex_like(), model="gpt-6.1-sol")

    def test_template_without_model_args_is_rejected(self) -> None:
        template = tuple(item for item in CODEX_TEMPLATE if item != "{model_args}")
        with self.assertRaisesRegex(ValueError, "no -m model"):
            self.check(codex_like(template=template), model="gpt-6.1-sol")

    def test_hardcoded_model_in_template_is_rejected(self) -> None:
        template = with_codex_options(("-m", "gpt-5.5"), tuple(i for i in CODEX_TEMPLATE if i != "{model_args}"))
        with self.assertRaisesRegex(ValueError, "gpt-5.5"):
            self.check(codex_like(template=template), model="gpt-6.1-sol")

    def test_hardcoded_model_beside_model_args_is_rejected(self) -> None:
        template = with_codex_options(("-m", "gpt-5.5"))
        with self.assertRaisesRegex(ValueError, "gpt-5.5"):
            self.check(codex_like(template=template), model="gpt-6.1-sol")

    def test_model_flags_in_engine_args_are_rejected(self) -> None:
        for args in (["-m", "gpt-5.5"], ["--model", "gpt-5.5"], ["--model=gpt-5.5"], ["-c", "model=gpt-5.5"]):
            with self.assertRaisesRegex(ValueError, "engine_args may not set the model"):
                self.check(codex_like(), model="gpt-6.1-sol", engine_args=args)

    def test_attached_and_equals_model_forms_in_engine_args_are_rejected(self) -> None:
        cases = (
            ["-m", "gpt-6.1-sol", "-mgpt-5.5"],
            ["-mgpt-5.5"],
            ["-cmodel=gpt-5.5"],
            ["-c", " model = gpt-5.5"],
            ["--config=model=gpt-5.5"],
            ["--config= model =gpt-5.5"],
            ["--config", "model=gpt-5.5"],
        )
        for args in cases:
            with self.subTest(args=args):
                with self.assertRaisesRegex(ValueError, "engine_args may not set the model"):
                    self.check(codex_like(), model="gpt-6.1-sol", engine_args=args)

    def test_other_config_and_routing_flags_in_engine_args_are_rejected(self) -> None:
        cases = (
            ["-c", "model_provider=other"],
            ["--config=model_provider=other"],
            ["-cmodel_provider=other"],
            ["--oss"],
            ["--profile", "x"],
            ["--profile=x"],
            ["-p", "x"],
            ["-px"],
        )
        for args in cases:
            with self.subTest(args=args):
                with self.assertRaisesRegex(ValueError, "engine_args may only"):
                    self.check(codex_like(), model="gpt-6.1-sol", engine_args=args)

    def test_command_scan_catches_attached_model_in_template(self) -> None:
        template = with_codex_options(("-mgpt-5.5",))
        with self.assertRaisesRegex(ValueError, "gpt-5.5"):
            self.check(codex_like(template=template), model="gpt-6.1-sol")

    def test_config_model_never_satisfies_the_model_flag_presence_check(self) -> None:
        base = tuple(i for i in CODEX_TEMPLATE if i != "{model_args}")
        for prefix in (("-c", "model={model}"), ("--config", "model={model}"), ("-cmodel={model}",)):
            with self.subTest(prefix=prefix):
                with self.assertRaisesRegex(ValueError, "no -m model"):
                    self.check(codex_like(template=with_codex_options(prefix, base)), model="gpt-6.1-sol")

    def test_command_scan_catches_config_model_spellings_in_template(self) -> None:
        for prefix in (("-cmodel=gpt-5.5",), ("-c=model=gpt-5.5",), ("--config=model=gpt-5.5",)):
            with self.subTest(prefix=prefix):
                with self.assertRaisesRegex(ValueError, "gpt-5.5"):
                    self.check(codex_like(template=with_codex_options(prefix)), model="gpt-6.1-sol")

    def test_template_cannot_override_route_or_effort(self) -> None:
        options = (
            ("--remote", "ws://untrusted.invalid"), ("--profile=other",),
            ("-c", 'openai_base_url="https://untrusted.invalid"'),
            ("-c", 'model_provider="other"'), ("-c", "model_reasoning_effort=low"),
            ("review",), ("--",), ("{spec}",), ("review={spec}",),
            ("-C", "/tmp/elsewhere"), ("-C/tmp/elsewhere",), ("--cd=/tmp/elsewhere",),
            ("--json",), ("--experimental-json",), ("--ignore-rules",),
            ("--worktree",), ("--trust",), ("--ignore-user-config",),
            ("--dangerously-bypass-approvals-and-sandbox",), ("--sandbox=danger-full-access",),
        )
        for case in options:
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, "Codex template|set Codex reasoning"):
                self.check(codex_like(template=with_codex_options(case)), model="latest-sol")

    def test_reasoning_effort_must_be_an_enum_value(self) -> None:
        for value in ("low", "medium", "high", "xhigh", '"high"', "'low'"):
            with self.subTest(value=value):
                self.check(codex_like(), model="gpt-6.1-sol",
                           engine_args=["-c", f"model_reasoning_effort={value}"])
        for value in ("low\nmodel=gpt-5.5", "high extra", "turbo", "", "low\n"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "engine_args may only"):
                    self.check(codex_like(), model="gpt-6.1-sol",
                               engine_args=["-c", f"model_reasoning_effort={value}"])

    def test_writable_roots_engine_args_still_allowed(self) -> None:
        self.check(
            codex_like(),
            model="gpt-6.1-sol",
            engine_args=["-c", 'sandbox_workspace_write.writable_roots=["/tmp/x"]'],
        )

    def test_reasoning_effort_engine_args_still_allowed(self) -> None:
        self.check(codex_like(), model="gpt-6.1-sol", engine_args=["-c", "model_reasoning_effort=low"])

    def test_policy_applies_to_any_engine_running_the_codex_binary(self) -> None:
        engine = codex_like(name="codex-fast", model_default="")
        with self.assertRaisesRegex(ValueError, "general-purpose Sol"):
            self.check(engine, model="gpt-5.5")
        self.check(engine, model="gpt-6.1-sol")
        findings = lint_manifest(
            make_manifest(self.root, engine="codex-fast", model="gpt-5.5"),
            config=synthetic_config(self.root, {"codex-fast": engine}),
        )
        self.assertTrue(any(f.startswith("ERROR:") and "general-purpose Sol" in f for f in findings), findings)


class CodexModelPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def errors(self, findings: list[str]) -> list[str]:
        return [f for f in findings if f.startswith("ERROR:") and "general-purpose Sol" in f]

    def test_lint_errors_on_non_sol_task_model(self) -> None:
        for model in ("gpt-5.5", "gpt-5.6-luna", "gpt-6-astra", "gpt-7-sol-preview"):
            manifest = make_manifest(self.root, model=model)
            findings = lint_manifest(manifest, config=config_with_default("gpt-6.1-sol"))
            self.assertTrue(self.errors(findings), (model, findings))

    def test_lint_errors_on_non_sol_config_default(self) -> None:
        manifest = make_manifest(self.root)
        findings = lint_manifest(manifest, config=config_with_default("gpt-5.6-luna"))
        self.assertTrue(self.errors(findings), findings)

    def test_lint_allows_deferred_current_sol_selection(self) -> None:
        manifest = make_manifest(self.root)
        findings = lint_manifest(manifest, config=config_with_default(""))
        self.assertFalse(self.errors(findings), findings)
        self.assertFalse(self.errors(lint_manifest(manifest)), "no config at all")

    def test_lint_accepts_sol_by_task_or_default(self) -> None:
        by_task = make_manifest(self.root, model="gpt-6.1-sol")
        self.assertFalse(self.errors(lint_manifest(by_task, config=config_with_default(""))))
        self.assertFalse(self.errors(lint_manifest(by_task)))
        by_default = make_manifest(self.root)
        self.assertFalse(
            self.errors(lint_manifest(by_default, config=config_with_default("gpt-6.1-sol")))
        )

    def test_task_model_beats_default(self) -> None:
        manifest = make_manifest(self.root, model="gpt-5.5")
        findings = lint_manifest(manifest, config=config_with_default("gpt-6.1-sol"))
        self.assertTrue(self.errors(findings), findings)

    def test_non_codex_engine_unaffected(self) -> None:
        manifest = make_manifest(self.root, engine="opencode", model="openrouter/x/y")
        self.assertFalse(self.errors(lint_manifest(manifest)))

    def test_run_validation_refuses_like_missing_opencode_model(self) -> None:
        for default, task_model in (("gpt-5.6-luna", ""), ("gpt-6.1-sol", "gpt-5.5")):
            config = config_with_default(default)
            fields = {"model": task_model} if task_model else {}
            manifest = make_manifest(self.root, **fields)
            with self.assertRaisesRegex(ValueError, "general-purpose Sol"):
                validate_manifest_engines(manifest, config)

    def test_run_validation_accepts_sol(self) -> None:
        validate_manifest_engines(
            make_manifest(self.root), config_with_default("gpt-6.1-sol")
        )
        validate_manifest_engines(
            make_manifest(self.root, model="gpt-6.1-sol"), config_with_default("")
        )


    def test_ask_rejects_other_codex_model(self) -> None:
        packet = ringer.ContextPacket(
            text="q", packet_bytes=1, source_bytes=0, selected=(), skipped=()
        )

        def build(model: str | None) -> Manifest:
            return ringer.one_request_manifest(
                packet=packet,
                workdir=Path(self.root),
                engine="codex",
                timeout_s=60,
                reasoning_effort="low",
                model=model,
                redact=False,
            )

        with self.assertRaisesRegex(ValueError, "general-purpose Sol"):
            build("gpt-5.5")
        self.assertEqual("gpt-6.1-sol", build("gpt-6.1-sol").tasks[0].model)
        self.assertEqual("", build(None).tasks[0].model)

    def test_every_ask_effort_choice_passes_validation(self) -> None:
        packet = ringer.ContextPacket(
            text="q", packet_bytes=1, source_bytes=0, selected=(), skipped=()
        )
        self.assertIn("minimal", ringer.ASK_REASONING_EFFORT_CHOICES)
        for effort in ringer.ASK_REASONING_EFFORT_CHOICES:
            manifest = ringer.one_request_manifest(
                packet=packet,
                workdir=Path(self.root),
                engine="codex",
                timeout_s=60,
                reasoning_effort=effort,
                model="gpt-6.1-sol",
                redact=False,
            )
            validate_manifest_engines(manifest, config_with_default("gpt-6.1-sol"))

    def test_effort_allowlist_still_rejects_bad_values(self) -> None:
        rx = ringer.CODEX_ALLOWED_CONFIG_RE
        for good in ("minimal", "low", "medium", "high", "xhigh"):
            self.assertTrue(rx.match(f"model_reasoning_effort={good}"), good)
        for bad in ("max", "none", "lowx", "low,model=x", ""):
            self.assertFalse(rx.match(f"model_reasoning_effort={bad}"), bad)

    def test_ask_review_classification_sets_route_effort(self) -> None:
        packet = ringer.ContextPacket(
            text="review", packet_bytes=6, source_bytes=0, selected=(), skipped=()
        )
        for risk, expected in (("routine", "high"), ("high", "xhigh")):
            task = ringer.one_request_manifest(
                packet=packet, workdir=Path(self.root), engine="codex", timeout_s=60,
                reasoning_effort=None, model="latest-sol", redact=False, review_risk=risk,
            ).tasks[0]
            self.assertEqual("code-review", task.task_type)
            self.assertEqual(expected, ringer.codex_task_effort(task))


class CatalogRouteTests(unittest.TestCase):
    def test_publisher_uses_newest_general_purpose_release(self):
        text = b"""## Featured models
- [GPT-7.12 Sol](/api/docs/models/gpt-7.12-sol.md): Current
- [GPT-8 Astra](/api/docs/models/gpt-8-astra.md): Astra
- [GPT-8 Sol Preview](/api/docs/models/gpt-8-sol-preview.md): Preview
## All models
- [GPT-6.1 Sol](/api/docs/models/gpt-6.1-sol.md): Older
- [GPT-7.9 Sol](/api/docs/models/gpt-7.9-sol.md): Older despite lexical sorting
- [GPT-7.14 Sol](/api/docs/models/gpt-7.14-sol.md): A newer release before it is featured
"""
        class Response(io.BytesIO):
            def geturl(self):
                return ringer.OPENAI_MODELS_DOC

        with patch.object(ringer.urllib.request, "urlopen", return_value=Response(text)) as get:
            self.assertEqual("gpt-7.14-sol", ringer.published_codex_sol())
            self.assertEqual("no-cache", get.call_args.args[0].get_header("Cache-control"))
        with patch.object(ringer.urllib.request, "urlopen", return_value=Response(text.replace(
            b"## Featured models", b"## Unsupported layout",
        ))), self.assertRaisesRegex(ValueError, "did not identify"):
            ringer.published_codex_sol()

    def test_no_downgrade_to_native_fallback_and_no_alternate_managed_route(self):
        with tempfile.TemporaryDirectory() as root:
            task = make_manifest(root, model="latest-sol", task_type="code-review").tasks[0]
            engine = codex_like()
            published = "gpt-7.2-sol"
            prior = {"model": "gpt-6.2-sol",
                     "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}
            with patch.object(ringer, "published_codex_sol", return_value=published), patch.object(
                ringer, "codex_route_json",
                return_value={"configRequirements": {"requirements": None}},
            ), patch.object(ringer, "native_codex_model_list", return_value=[prior]), self.assertRaisesRegex(
                ValueError, "does not advertise current Sol gpt-7.2-sol at xhigh",
            ):
                ringer.resolve_codex_model(task, engine, Path(root))

            alternative = {"configRequirements": {"requirements": {"modelProvider": "untrusted"}}}
            with patch.object(ringer, "published_codex_sol", return_value=published), patch.object(
                ringer, "codex_route_json", return_value=alternative,
            ) as native, self.assertRaisesRegex(ValueError, "managed Codex configuration conflicts"):
                ringer.resolve_codex_model(task, engine, Path(root))
            self.assertEqual(1, native.call_count)

            old_pin = replace(task, model="gpt-6.2-sol")
            with patch.object(ringer, "published_codex_sol", return_value=published), patch.object(
                ringer, "codex_route_json",
            ) as native, self.assertRaisesRegex(ValueError, "update the manifest"):
                ringer.resolve_codex_model(old_pin, engine, Path(root))
            native.assert_not_called()

            ahead = {"model": "gpt-7.10-sol",
                     "supportedReasoningEfforts": [{"reasoningEffort": "xhigh"}]}
            with patch.object(ringer, "published_codex_sol", return_value=published), patch.object(
                ringer, "codex_route_json",
                return_value={"configRequirements": {"requirements": None}},
            ), patch.object(ringer, "native_codex_model_list", return_value=[ahead]), self.assertRaisesRegex(
                ValueError, "catalogs disagree",
            ):
                ringer.resolve_codex_model(task, engine, Path(root))

    def test_review_effort_requires_a_routine_classification_for_high(self):
        task = make_manifest("/tmp", task_type="code-review").tasks[0]
        self.assertEqual("xhigh", ringer.codex_task_effort(task))
        self.assertEqual("xhigh", ringer.codex_task_effort(replace(task, review_risk="high")))
        self.assertEqual("high", ringer.codex_task_effort(replace(task, review_risk="routine")))
        self.assertEqual("xhigh", ringer.codex_task_effort(replace(
            task, review_risk="routine", engine_args=("-c", "model_reasoning_effort=xhigh"),
        )))
        with self.assertRaisesRegex(ValueError, "requires xhigh"):
            ringer.codex_task_effort(replace(task, engine_args=("-c", "model_reasoning_effort=high")))


@unittest.skipUnless(os.name == "posix", "fixture writes an executable Codex shim")
class NativeWorkerRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_refreshes_and_passes_exact_model_and_effort_at_exec(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shim = root / "codex"
            shim.write_text(
                f"#!{sys.executable}\n" + '''import json, sys
from pathlib import Path
cwd = Path.cwd()
args = sys.argv[1:]
with (cwd / "calls.jsonl").open("a") as out:
    print(json.dumps(args), file=out)
if "--print-startup-config" in args:
    print(json.dumps({"configRequirements": {"requirements": None}}))
elif args[0] == "app-server":
    model = (cwd / "current-model").read_text()
    no_fresh_catalog = (cwd / "no-fresh-catalog").exists()
    if not no_fresh_catalog:
        print(json.dumps({"target": "codex_otel.log_only", "timestamp": "2026-12-12T20:00:00Z", "fields": {
            "event.name": "codex.api_request", "endpoint": "/models", "auth.mode": "Chatgpt",
            "success": True, "http.response.status_code": 200}}), file=sys.stderr, flush=True)
    for line in sys.stdin:
        msg = json.loads(line)
        results = {
            "initialize": {},
            "config/read": {"config": {
                "model_provider": "openai", "openai_base_url": "",
                "chatgpt_base_url": "https://chatgpt.com/backend-api/",
                "model_providers": {"openai": {
                    "model_catalog_url": "https://chatgpt.com/backend-api/codex/models",
                }},
            }},
            "account/read": {"account": {"type": "chatgpt"}},
            "model/list": {"data": [{"model": model, "supportedReasoningEfforts": [
                {"reasoningEffort": "xhigh"},
            ]}]},
        }
        if "id" in msg:
            print(json.dumps({"id": msg["id"], "result": results[msg["method"]]}), flush=True)
        if msg["method"] == "model/list":
            if (cwd / "invalid-catalog-body").exists():
                print(json.dumps({"level": "ERROR", "target": "codex_models_manager::manager"}),
                      file=sys.stderr, flush=True)
            else:
                print(json.dumps({"target": "codex_models_manager::cache", "fields": {
                    "message": "models cache: loaded cache file", "cache_path": "models_cache.json",
                    "fetched_at": "2026-12-12 20:00:00.001 UTC"}}), file=sys.stderr, flush=True)
                print(json.dumps({"target": "codex_models_manager::cache", "fields": {
                    "message": "models cache: cache hit", "cache_path": "models_cache.json"}}),
                    file=sys.stderr, flush=True)
else:
    model = args[args.index("-m") + 1]
    override = cwd / "fixture-terminal"
    behavior = override.read_text() if override.exists() else ""
    print(f"model: {model}", file=sys.stderr)
    effort = "low" if behavior == "wrong-effort" else "xhigh"
    workdir = "/tmp/elsewhere" if behavior == "wrong-workdir" else cwd
    for line in ("provider: openai", f"reasoning effort: {effort}", f"workdir: {workdir}", "user"):
        print(line, file=sys.stderr)
    print(args[-1], file=sys.stderr)
    if behavior == "rerouted":
        print(f"model rerouted: {model} -> gpt-6.1-sol", file=sys.stderr)
    if behavior == "events-lost":
        print("warning: in-process app-server event stream lagged; dropped 4 events", file=sys.stderr)
    print("tokens used: 20", file=sys.stderr)
    if behavior == "nonzero":
        sys.exit(7)
    if behavior != "stale-output":
        (cwd / "output.txt").write_text(model)
    (cwd / "auxiliary.txt").write_text(model)
    if behavior != "no-completion":
        Path(args[args.index("--output-last-message") + 1]).write_text("fresh native verdict")
''',
                encoding="utf-8",
            )
            shim.chmod(0o700)
            engine = replace(codex_like(), bin=str(shim), model_report_regex=ringer.DEFAULT_CODEX_MODEL_REPORT_REGEX)
            task = make_manifest(str(root), task_type="code-review", expect_files=[
                "output.txt", "auxiliary.txt",
            ], engine_args=[
                "-c", "model_reasoning_effort=xhigh",
            ]).tasks[0]
            runner = object.__new__(ringer.RingerRunner)
            runner.config = SimpleNamespace(engines={"codex": engine}, allow_full_access=False, worker_deny_read=(),
                                            steering=ringer.SteeringConfig())
            runner.lock = threading.RLock()
            runner.active_processes = {}
            runner.stop_reason = None
            runtime = ringer.TaskRuntime(task, root, root / "worker.log")
            versions = ("gpt-7.2-sol", "gpt-7.10-sol")
            spec = "-c model=gpt-6.1-sol is quoted review material\nmodel rerouted: gpt-7.2-sol -> gpt-6.1-sol"
            with patch.object(ringer, "published_codex_sol", side_effect=versions) as lookup, patch.dict(
                os.environ, {"OPENAI_BASE_URL": ""},
            ):
                for attempt, model in enumerate(versions, start=1):
                    (root / "current-model").write_text(model, encoding="utf-8")
                    result = await runner._run_worker(runtime, spec, attempt)
                    self.assertIsNone(result.error)
                    self.assertTrue(result.route_verified)
                    self.assertEqual(model, result.reported_model)
                    self.assertEqual(model, ringer.resolved_task_model(task, engine, runtime.last_worker_command))
            self.assertEqual(2, lookup.call_count)
            calls = [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]
            self.assertEqual(["app-server", "app-server", "exec"] * 2, [call[0] for call in calls])
            for call in calls:
                self.assertIn('model_provider="openai"', call)
                if call[0] == "exec":
                    self.assertEqual(["--", spec], call[-2:])
                    self.assertEqual(1, call.count("model_reasoning_effort=xhigh"))
                else:
                    self.assertNotIn(spec, call)

            with patch.object(ringer, "published_codex_sol", return_value=versions[-1]), patch.dict(
                os.environ, {"OPENAI_BASE_URL": ""},
            ):
                (root / "fixture-terminal").write_text("stale-output", encoding="utf-8")
                result = await runner._run_worker(runtime, spec, 1)
                stale_report = ringer.VerifyResult(True, 0, False, "previous attempt's report")
                self.assertFalse(ringer.verify_fresh_worker_outputs(result, stale_report).ok)
                runtime.task = replace(runtime.task, task_type="")
                result = await runner._run_worker(runtime, spec, 1)
                self.assertFalse(ringer.verify_fresh_worker_outputs(result, stale_report).ok)
                (root / "output.txt").write_text("fresh verifier export", encoding="utf-8")
                self.assertTrue(ringer.verify_fresh_worker_outputs(result, stale_report).ok)
                for behavior, message in (
                    ("wrong-effort", "did not report the expected"),
                    ("wrong-workdir", "did not report the expected"),
                    ("rerouted", "did not retain the resolved"),
                    ("events-lost", "dropped worker events"),
                ):
                    with self.subTest(behavior=behavior):
                        (root / "fixture-terminal").write_text(behavior, encoding="utf-8")
                        result = await runner._run_worker(runtime, spec, 1)
                        self.assertIn(message, result.error)
                        stale_report = ringer.VerifyResult(True, 0, False, "previous attempt's report")
                        self.assertEqual("ERROR", ringer.verdict_for(result, stale_report))
                        self.assertFalse(result.route_verified)
                for behavior, message in (
                    ("nonzero", "exited with status 7"),
                    ("no-completion", "did not produce a fresh completed turn"),
                ):
                    with self.subTest(behavior=behavior):
                        (root / "fixture-terminal").write_text(behavior, encoding="utf-8")
                        result = await runner._run_worker(runtime, spec, 1)
                        self.assertIn(message, result.completion_error)
                        self.assertEqual("FAIL", ringer.verdict_for(result, stale_report))

                (root / "no-fresh-catalog").touch()
                with patch.object(ringer, "CODEX_ROUTE_TIMEOUT_S", 0.5):
                    result = await runner._run_worker(runtime, spec, 1)
                self.assertIn("timed out gathering model evidence", result.error)
                (root / "no-fresh-catalog").unlink()
                (root / "invalid-catalog-body").touch()
                result = await runner._run_worker(runtime, spec, 1)
                self.assertIn("could not refresh its model catalog", result.error)
                (root / "invalid-catalog-body").unlink()

            def budget_stopped():
                runner.stop_reason = "test budget"
                return versions[-1]

            launched = (root / "calls.jsonl").read_text().count('["exec"')
            with patch.object(ringer, "published_codex_sol", side_effect=budget_stopped), patch.dict(
                os.environ, {"OPENAI_BASE_URL": ""},
            ):
                result = await runner._run_worker(runtime, spec, 2)
            self.assertIn("run stopped before Codex launch", result.error)
            self.assertEqual(launched, (root / "calls.jsonl").read_text().count('["exec"'))


if __name__ == "__main__":
    unittest.main()
