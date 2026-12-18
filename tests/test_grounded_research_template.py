from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ringer import Manifest, lint_manifest  # noqa: E402
from test_lint import sol_config  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "templates" / "grounded-research"
CHECK_SCRIPT = KIT / "checks" / "grounded-analysis.py"

CORPUS = """# Corpus: widget market

- Widgets grew 12% in 2026. Source: https://example.org/widgets/2026-report
- Acme leads with 40% share. Source: https://news.example.com/acme-share?id=7
- Gadget prices fell. Source: https://stats.example.net/gadgets/
"""

FILLER = " ".join(["analysis"] * 160)


class GroundedResearchTemplateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="grounded-research-")
        self.dir = Path(self.tmp.name)
        self.corpus = self.dir / "corpus.md"
        self.corpus.write_text(CORPUS, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_check(self, report: str, *extra: str) -> subprocess.CompletedProcess[str]:
        path = self.dir / "report.md"
        path.write_text(report, encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(CHECK_SCRIPT), "--report", str(path), "--corpus", str(self.corpus), *extra],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )

    def test_manifest_lints_clean(self) -> None:
        manifest = Manifest.from_path(KIT / "manifest.json")
        self.assertEqual([], lint_manifest(manifest, config=sol_config()))

    def test_manifest_has_no_feeder_references(self) -> None:
        for path in KIT.rglob("*"):
            if path.is_file() and path.suffix in {".json", ".md", ".py"}:
                text = path.read_text(encoding="utf-8").lower()
                for banned in ("feeder", "wire_class", "fleet"):
                    self.assertNotIn(banned, text, f"{path} mentions {banned}")

    def test_good_report_passes(self) -> None:
        report = (
            "# Widgets\n\nGrowth was 12% (https://example.org/widgets/2026-report). "
            "Acme leads (https://news.example.com/acme-share?id=7). "
            f"Prices fell (https://stats.example.net/gadgets). {FILLER}\n"
        )
        result = self.run_check(report)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS", result.stdout)

    def test_invented_url_fails_and_is_named(self) -> None:
        report = (
            "# Widgets\n\nGrowth was 12% (https://example.org/widgets/2026-report). "
            "Acme leads (https://news.example.com/acme-share?id=7). "
            f"Rivals collapsed (https://invented.example.io/fake-study). {FILLER}\n"
        )
        result = self.run_check(report)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("invented.example.io/fake-study", result.stdout)

    def test_deeper_path_on_corpus_domain_is_not_grounded(self) -> None:
        report = (
            "# Widgets\n\nGrowth (https://example.org/widgets/2026-report) and "
            "(https://news.example.com/acme-share?id=7) plus "
            f"(https://example.org/widgets/2026-report-made-up). {FILLER}\n"
        )
        result = self.run_check(report)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("2026-report-made-up", result.stdout)

    def test_uppercase_scheme_invented_url_fails(self) -> None:
        report = (
            "(https://example.org/widgets/2026-report) (https://news.example.com/acme-share?id=7) "
            f"(HTTPS://Invented.example.io/z) {FILLER}"
        )
        result = self.run_check(report)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("invented.example.io/z", result.stdout)

    def test_schemeless_invented_citation_fails(self) -> None:
        for cite in ("www.invented.example.io/paper", "WWW.invented.example.io"):
            with self.subTest(cite=cite):
                report = (
                    "(https://example.org/widgets/2026-report) (https://news.example.com/acme-share?id=7) "
                    f"see {cite} for more. {FILLER}"
                )
                result = self.run_check(report)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("invented.example.io", result.stdout)

    def test_schemeless_and_http_citations_of_corpus_urls_pass(self) -> None:
        report = (
            "Growth: https://example.org/widgets/2026-report/. Share: http://news.example.com/acme-share?id=7. "
            "Not URLs: report.md, checks/grounded-analysis.py, Node.js/Deno, ASP.NET/Core, "
            f"Vue.js/React, report.md/notes.md, e.g./i.e., v1.2.3/v2. {FILLER}"
        )
        result = self.run_check(report)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_too_few_corpus_urls_fails(self) -> None:
        report = f"# Widgets\n\nGrowth (https://example.org/widgets/2026-report). {FILLER}\n"
        result = self.run_check(report, "--min-urls", "2")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("need >=2", result.stdout)

    def test_thin_report_fails(self) -> None:
        report = "Growth (https://example.org/widgets/2026-report) (https://news.example.com/acme-share?id=7)."
        result = self.run_check(report)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("too thin", result.stdout)

    def test_missing_corpus_fails(self) -> None:
        self.corpus.unlink()
        result = self.run_check(f"(https://example.org/widgets/2026-report) {FILLER}")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("corpus", result.stdout)


if __name__ == "__main__":
    unittest.main()
