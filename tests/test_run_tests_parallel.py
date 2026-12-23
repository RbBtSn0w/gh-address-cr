"""Unit tests for scripts/run_tests_parallel.py."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import run_tests_parallel as parallel
from tests.helpers import ROOT

SCRIPT = ROOT / "scripts" / "run_tests_parallel.py"


class RunTestsParallelTests(unittest.TestCase):
    def test_discover_uses_tests_dotted_targets_and_keeps_plugin_packaging_sequential(self):
        units = parallel.discover_test_units("tests", top_level_dir=".", split_threshold=20)
        labels = [unit.label for unit in units]

        self.assertTrue(labels)
        self.assertTrue(all(label.startswith("tests.") for label in labels))
        self.assertFalse(any("evals.finding-resolution.samples" in label for label in labels))

        # Sequential module stays a single unsplit unit even though it has > 20 tests.
        plugin_units = [unit for unit in units if unit.label.startswith("tests.test_plugin_packaging")]
        self.assertEqual(len(plugin_units), 1)
        self.assertEqual(plugin_units[0].label, "tests.test_plugin_packaging")
        self.assertEqual(plugin_units[0].targets, ("tests.test_plugin_packaging",))
        self.assertGreater(plugin_units[0].test_count, 20)

        # Verify LPT descending order by test_count.
        counts = [unit.test_count for unit in units]
        self.assertEqual(counts, sorted(counts, reverse=True))

    def test_large_module_splits_by_discovered_leaf_classes_and_chunks_oversized_class(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            pkg = root / "sample_tests"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            # Inherited base class + two concrete subclasses; load_tests keeps only the two
            # concrete suites so subclass reflection would wrongly execute BaseCase or double-count.
            (pkg / "test_big.py").write_text(
                "\n".join([
                    "import unittest",
                    "class BaseCase(unittest.TestCase):",
                    "    def test_shared(self):",
                    "        pass",
                    "class AlphaTests(BaseCase):",
                    "    def test_a1(self): pass",
                    "    def test_a2(self): pass",
                    "    def test_a3(self): pass",
                    "class BetaTests(BaseCase):",
                    "    def test_b1(self): pass",
                    "def load_tests(loader, tests, pattern):",
                    "    suite = unittest.TestSuite()",
                    "    suite.addTests(loader.loadTestsFromTestCase(AlphaTests))",
                    "    suite.addTests(loader.loadTestsFromTestCase(BetaTests))",
                    "    return suite",
                ]),
                encoding="utf-8",
            )
            (pkg / "test_small.py").write_text(
                "\n".join([
                    "import unittest",
                    "class SmallTests(unittest.TestCase):",
                    "    def test_one(self): pass",
                ]),
                encoding="utf-8",
            )

            sys.path.insert(0, str(root))
            try:
                units = parallel.discover_test_units(
                    str(pkg),
                    top_level_dir=str(root),
                    split_threshold=3,
                    loader=unittest.TestLoader(),
                )
            finally:
                sys.path.remove(str(root))
                for mod in list(sys.modules):
                    if mod == "sample_tests" or mod.startswith("sample_tests."):
                        sys.modules.pop(mod, None)

        # AlphaTests has 4 tests (> split_threshold=3), so it chunks into 3 + 1; BetaTests has 2; test_small has 1.
        self.assertEqual(
            [(u.label, u.test_count) for u in units],
            [
                ("sample_tests.test_big.AlphaTests[1/2]", 3),
                ("sample_tests.test_big.BetaTests", 2),
                ("sample_tests.test_big.AlphaTests[2/2]", 1),
                ("sample_tests.test_small", 1),
            ],
        )
        alpha_targets = [target for unit in units if "AlphaTests" in unit.label for target in unit.targets]
        self.assertEqual(
            sorted(alpha_targets),
            [
                "sample_tests.test_big.AlphaTests.test_a1",
                "sample_tests.test_big.AlphaTests.test_a2",
                "sample_tests.test_big.AlphaTests.test_a3",
                "sample_tests.test_big.AlphaTests.test_shared",
            ],
        )

    def test_worker_env_and_commands(self):
        env = parallel.build_worker_env(ROOT, coverage_file="/tmp/cov/.coverage", base_env={"PATH": "/bin"})
        self.assertEqual(env["PYTHONPATH"], f"{ROOT / 'src'}{os.pathsep}{ROOT}")
        self.assertEqual(env["COVERAGE_FILE"], "/tmp/cov/.coverage")

        plain_cmd = parallel.build_worker_command(["tests.test_cli_otel_context"], coverage=False)
        self.assertEqual(plain_cmd, [sys.executable, "-m", "unittest", "tests.test_cli_otel_context"])

        cov_cmd = parallel.build_worker_command(["tests.test_cli_otel_context"], coverage=True)
        self.assertEqual(
            cov_cmd,
            [sys.executable, "-m", "coverage", "run", "--parallel-mode", "-m", "unittest", "tests.test_cli_otel_context"],
        )

    def test_execute_units_isolates_coverage_shards_and_skips_combine_on_failure(self):
        units = [
            parallel.TestUnit("tests.test_a", ("tests.test_a",), 3),
            parallel.TestUnit("tests.test_b", ("tests.test_b",), 2),
        ]
        seen_cov_files: list[str] = []
        finalize_calls: list[list[str]] = []

        def fake_subprocess_run(cmd, *, cwd, env, capture_output=False, text=False, check=False):
            if "unittest" in cmd:
                seen_cov_files.append(env["COVERAGE_FILE"])
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="OK\n")
            finalize_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("scripts.run_tests_parallel.ProcessPoolExecutor") as executor_cls:
            executor = executor_cls.return_value.__enter__.return_value

            def submit_sync(fn, *args, **kwargs):
                fut = Mock()
                fut.result.return_value = fn(*args, **kwargs)
                return fut

            executor.submit.side_effect = submit_sync
            with (
                patch("scripts.run_tests_parallel.as_completed", side_effect=lambda futs: list(futs)),
                patch("scripts.run_tests_parallel.subprocess.run", side_effect=fake_subprocess_run),
            ):
                results, exit_code = parallel.execute_units(units, workers=2, coverage=True, root=ROOT)

        self.assertEqual(exit_code, 0)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(set(seen_cov_files)), 1)
        self.assertNotEqual(Path(seen_cov_files[0]).parent, ROOT)
        self.assertEqual(
            [cmd[1:4] for cmd in finalize_calls],
            [["-m", "coverage", "combine"], ["-m", "coverage", "report"]],
        )

        # Now simulate one worker failing: coverage combine/report MUST NOT run and exit_code must be non-zero.
        finalize_calls.clear()

        def failing_subprocess_run(cmd, *, cwd, env, capture_output=False, text=False, check=False):
            if "unittest" in cmd:
                rc = 1 if cmd[-1] == "tests.test_b" else 0
                return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="FAIL\n" if rc else "OK\n")
            finalize_calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("scripts.run_tests_parallel.ProcessPoolExecutor") as executor_cls:
            executor = executor_cls.return_value.__enter__.return_value

            def submit_sync(fn, *args, **kwargs):
                fut = Mock()
                fut.result.return_value = fn(*args, **kwargs)
                return fut

            executor.submit.side_effect = submit_sync
            with (
                patch("scripts.run_tests_parallel.as_completed", side_effect=lambda futs: list(futs)),
                patch("scripts.run_tests_parallel.subprocess.run", side_effect=failing_subprocess_run),
            ):
                results, exit_code = parallel.execute_units(units, workers=2, coverage=True, root=ROOT)

        self.assertEqual(exit_code, 1)
        self.assertEqual(finalize_calls, [])

    def test_list_dry_run_prints_units_without_executing(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--list"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tests.test_plugin_packaging", result.stdout)
        self.assertIn("Total:", result.stdout)


if __name__ == "__main__":
    unittest.main()
