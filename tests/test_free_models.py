"""scripts/free_models.py parses OpenRouter's public model list offline."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from decimal import Decimal
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "free_models.py"
FIXTURE = ROOT / "tests" / "fixtures" / "openrouter" / "models.json"


def load_module():
    spec = importlib.util.spec_from_file_location("free_models", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(module)
    return module


fm = load_module()


class ParseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.models = {m.id: m for m in fm.parse_models(self.payload)}

    def test_skips_entries_without_usable_id_or_price(self) -> None:
        self.assertNotIn("vendor/no-pricing", self.models)
        self.assertNotIn("vendor/bad-price", self.models)
        self.assertNotIn("openrouter/auto", self.models)  # variable (-1) pricing
        self.assertEqual(7, len(self.models))

    def test_free_by_zero_price_or_suffix(self) -> None:
        self.assertTrue(self.models["vendor/zero-priced"].free)
        self.assertTrue(self.models["vendor/suffix-free:free"].free)
        self.assertFalse(self.models["vendor/cheap-paid"].free)

    def test_free_suffix_with_variable_price_is_kept_as_free(self) -> None:
        m = self.models["vendor/var-free:free"]
        self.assertTrue(m.free)
        self.assertIsNone(m.input_per_m)

    def test_price_is_per_million_tokens(self) -> None:
        m = self.models["vendor/cheap-paid"]
        self.assertEqual(Decimal("0.12"), m.input_per_m)
        self.assertEqual(Decimal("0.3"), m.output_per_m)
        self.assertEqual(262144, m.context_length)

    def test_tools_from_supported_parameters(self) -> None:
        self.assertTrue(self.models["vendor/zero-priced"].tools)
        self.assertFalse(self.models["vendor/suffix-free:free"].tools)

    def test_ringer_model_string(self) -> None:
        self.assertEqual("openrouter/vendor/cheap-paid", self.models["vendor/cheap-paid"].ringer_model)

    def test_free_set_matches_ringer_catalog(self) -> None:
        sys.path.insert(0, str(ROOT))
        import ringer

        catalog = ringer.normalize_catalog_payload(self.payload, fetched_at="")
        self.assertEqual({m["id"] for m in catalog if m["free"]},
                         {m.id for m in self.models.values() if m.free})

    def test_rejects_payload_without_data_list(self) -> None:
        with self.assertRaises(ValueError):
            fm.parse_models({"error": "nope"})


class SelectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.models = fm.parse_models(json.loads(FIXTURE.read_text(encoding="utf-8")))

    def test_free_only_without_max_price(self) -> None:
        free, paid = fm.select(self.models, max_price=None)
        self.assertEqual(["vendor/suffix-free:free", "vendor/var-free:free", "vendor/zero-priced"], [m.id for m in free])
        self.assertEqual([], paid)

    def test_max_price_bounds_input_and_output_and_sorts_cheapest_first(self) -> None:
        _free, paid = fm.select(self.models, max_price=Decimal("0.5"))
        self.assertEqual(["vendor/cheaper-paid", "vendor/cheap-paid"], [m.id for m in paid])
        _free, paid = fm.select(self.models, max_price=Decimal("0.2"))
        self.assertEqual(["vendor/cheaper-paid"], [m.id for m in paid])

    def test_price_exactly_at_bound_is_included(self) -> None:
        _free, paid = fm.select(self.models, max_price=Decimal("1.14"))
        self.assertIn("vendor/at-bound", [m.id for m in paid])


class CliTests(unittest.TestCase):
    def run_main(self, *args: str) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf), redirect_stderr(io.StringIO()):
            code = fm.main(["--input", str(FIXTURE), *args])
        self.assertEqual(0, code)
        return buf.getvalue()

    def test_json_output_is_pasteable(self) -> None:
        rows = json.loads(self.run_main("--json", "--max-price", "0.5"))
        by_id = {r["id"]: r for r in rows}
        self.assertEqual("openrouter/vendor/zero-priced", by_id["vendor/zero-priced"]["model"])
        self.assertTrue(by_id["vendor/zero-priced"]["free"])
        self.assertFalse(by_id["vendor/cheap-paid"]["free"])
        self.assertEqual({"model", "id", "free", "context_length", "input_usd_per_1m", "output_usd_per_1m", "tools"},
                         set(by_id["vendor/cheap-paid"]))
        self.assertNotIn("vendor/pricey", by_id)

    def test_text_output_has_pasteable_lines_and_privacy_warning(self) -> None:
        out = self.run_main("--max-price", "0.5")
        self.assertIn('"model": "openrouter/vendor/zero-priced"', out)
        self.assertIn('"model": "openrouter/vendor/cheaper-paid"', out)
        self.assertIn("log or train on prompts", out)

    def test_tools_only_filter(self) -> None:
        rows = json.loads(self.run_main("--json", "--max-price", "0.5", "--tools-only"))
        self.assertEqual(["vendor/var-free:free", "vendor/zero-priced", "vendor/cheap-paid"], [r["id"] for r in rows])

    def test_nan_price_is_an_error_not_a_traceback(self) -> None:
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"data": [{"id": "v/nan", "pricing": {"prompt": "NaN", "completion": "0"}}]}, fh)
        self.addCleanup(Path(fh.name).unlink)
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = fm.main(["--input", fh.name])
        self.assertEqual(1, code)
        self.assertIn("could not read the model list", err.getvalue())

    def test_script_runs_standalone_without_network(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--input", str(FIXTURE), "--json"],
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(3, len(json.loads(result.stdout)))


if __name__ == "__main__":
    unittest.main()
