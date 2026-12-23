#!/usr/bin/env python3
"""Run the unittest suite in parallel across isolated worker processes."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import defaultdict
from collections.abc import Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
DEFAULT_SPLIT_THRESHOLD = 20
MAX_CLASS_CHUNK_SIZE = 8
SEQUENTIAL_MODULES = frozenset({"tests.test_plugin_packaging"})


@dataclass(frozen=True, slots=True)
class TestUnit:
    label: str
    targets: tuple[str, ...]
    test_count: int


@dataclass(frozen=True, slots=True)
class WorkerResult:
    unit: TestUnit
    returncode: int
    stdout: str
    stderr: str
    duration: float


def _default_workers() -> int:
    return min(os.cpu_count() or 2, 4)


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected integer >= 1, got {raw!r}")
    return value


def _ensure_import_paths(root: Path = ROOT) -> None:
    for entry in (str(root), str(root / "src")):
        if entry not in sys.path:
            sys.path.insert(0, entry)


def _iter_leaf_cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_leaf_cases(item)
        else:
            yield item


def _case_identity(case: unittest.TestCase) -> tuple[str, str | None, str | None]:
    case_type = type(case)
    module = case_type.__module__
    if module == "unittest.loader":
        # _FailedTest stores the target module name in _testMethodName.
        return getattr(case, "_testMethodName", case.id()), None, None
    method_name = getattr(case, "_testMethodName", None)
    return module, case_type.__qualname__, method_name


def schedule_lpt(units: Sequence[TestUnit]) -> list[TestUnit]:
    """Order units by descending test count (Longest Processing Time first)."""
    return sorted(units, key=lambda unit: (-unit.test_count, unit.label))


def _chunk_class_methods(
    module: str,
    class_name: str,
    methods: Sequence[str],
    *,
    split_threshold: int,
) -> list[TestUnit]:
    chunk_size = max(1, min(split_threshold, MAX_CLASS_CHUNK_SIZE))
    chunks = [methods[idx : idx + chunk_size] for idx in range(0, len(methods), chunk_size)]
    total_chunks = len(chunks)
    return [
        TestUnit(
            label=f"{module}.{class_name}[{index}/{total_chunks}]",
            targets=tuple(f"{module}.{class_name}.{method}" for method in chunk),
            test_count=len(chunk),
        )
        for index, chunk in enumerate(chunks, start=1)
    ]


def _build_module_units(
    module: str,
    class_methods: dict[str | None, list[str | None]],
    *,
    split_threshold: int,
    sequential_modules: frozenset[str],
) -> list[TestUnit]:
    total = sum(len(methods) for methods in class_methods.values())
    can_split_module = (
        module not in sequential_modules
        and total > split_threshold
        and all(class_name is not None for class_name in class_methods)
    )
    if not can_split_module:
        return [TestUnit(label=module, targets=(module,), test_count=total)]

    units: list[TestUnit] = []
    for class_name, methods in class_methods.items():
        assert class_name is not None
        if len(methods) > split_threshold and all(method is not None for method in methods):
            concrete_methods = [method for method in methods if method is not None]
            units.extend(
                _chunk_class_methods(
                    module,
                    class_name,
                    concrete_methods,
                    split_threshold=split_threshold,
                )
            )
        else:
            target = f"{module}.{class_name}"
            units.append(TestUnit(label=target, targets=(target,), test_count=len(methods)))
    return units


def discover_test_units(
    start_dir: str = "tests",
    top_level_dir: str = ".",
    *,
    split_threshold: int = DEFAULT_SPLIT_THRESHOLD,
    sequential_modules: frozenset[str] = SEQUENTIAL_MODULES,
    loader: unittest.TestLoader | None = None,
) -> list[TestUnit]:
    """Discover leaf TestCases and schedule module/class/chunk units via LPT."""
    if loader is None:
        active_loader = (
            unittest.defaultTestLoader if start_dir == "tests" and top_level_dir == "." else unittest.TestLoader()
        )
    else:
        active_loader = loader

    suite = active_loader.discover(start_dir, top_level_dir=top_level_dir)
    by_module: dict[str, dict[str | None, list[str | None]]] = defaultdict(lambda: defaultdict(list))
    for case in _iter_leaf_cases(suite):
        module, class_name, method_name = _case_identity(case)
        by_module[module][class_name].append(method_name)

    units: list[TestUnit] = []
    for module, class_methods in by_module.items():
        units.extend(
            _build_module_units(
                module,
                class_methods,
                split_threshold=split_threshold,
                sequential_modules=sequential_modules,
            )
        )
    return schedule_lpt(units)


def build_worker_env(
    root: Path = ROOT,
    *,
    coverage_file: str | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    pythonpath = f"{root / 'src'}{os.pathsep}{root}"
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{pythonpath}{os.pathsep}{existing}" if existing else pythonpath
    if coverage_file is not None:
        env["COVERAGE_FILE"] = coverage_file
    return env


def build_worker_command(
    targets: Sequence[str],
    *,
    coverage: bool,
    python_executable: str = sys.executable,
) -> list[str]:
    if coverage:
        return [python_executable, "-m", "coverage", "run", "--parallel-mode", "-m", "unittest", *targets]
    return [python_executable, "-m", "unittest", *targets]


def _run_unit(
    unit: TestUnit,
    *,
    root: Path,
    coverage: bool,
    coverage_file: str | None,
) -> WorkerResult:
    cmd = build_worker_command(unit.targets, coverage=coverage)
    env = build_worker_env(root, coverage_file=coverage_file)
    started = time.monotonic()
    completed = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, check=False)
    elapsed = time.monotonic() - started
    return WorkerResult(
        unit=unit,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        duration=elapsed,
    )


def _run_coverage_finalize(root: Path, coverage_file: str) -> int:
    env = build_worker_env(root, coverage_file=coverage_file)
    for subcmd in ("combine", "report"):
        completed = subprocess.run(
            [sys.executable, "-m", "coverage", subcmd],
            cwd=root,
            env=env,
            check=False,
        )
        if completed.returncode != 0:
            return completed.returncode
    return 0


def execute_units(
    units: Sequence[TestUnit],
    *,
    workers: int,
    coverage: bool,
    root: Path = ROOT,
) -> tuple[list[WorkerResult], int]:
    """Run all units in a ProcessPoolExecutor and finalize coverage on full success."""
    if not units:
        return [], 0

    with tempfile.TemporaryDirectory(prefix="gh-address-cr-cov-") as tmp_dir:
        coverage_file = str(Path(tmp_dir) / ".coverage") if coverage else None
        results: list[WorkerResult] = []
        with ProcessPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    _run_unit,
                    unit,
                    root=root,
                    coverage=coverage,
                    coverage_file=coverage_file,
                )
                for unit in units
            ]
            for future in as_completed(futures):
                results.append(future.result())

        failures = [result for result in results if result.returncode != 0]
        if failures:
            return results, 1
        if coverage and coverage_file is not None:
            return results, _run_coverage_finalize(root, coverage_file)
        return results, 0


def _print_unit_list(units: Sequence[TestUnit]) -> None:
    total_tests = sum(unit.test_count for unit in units)
    for index, unit in enumerate(units, start=1):
        print(f"{index:3d}. {unit.label} ({unit.test_count})")
    print(f"Total: {total_tests} tests across {len(units)} units")


def _print_run_summary(results: Sequence[WorkerResult], elapsed: float) -> None:
    failures = [result for result in results if result.returncode != 0]
    for result in sorted(failures, key=lambda item: item.unit.label):
        print(
            f"\n=== FAILED: {result.unit.label} (exit={result.returncode}, {result.duration:.2f}s) ===",
            file=sys.stderr,
        )
        if result.stdout:
            print(result.stdout, file=sys.stderr, end="" if result.stdout.endswith("\n") else "\n")
        if result.stderr:
            print(result.stderr, file=sys.stderr, end="" if result.stderr.endswith("\n") else "\n")

    total_tests = sum(result.unit.test_count for result in results)
    status = "FAILED" if failures else "OK"
    print(f"{status}: {total_tests} tests in {len(results)} units across {elapsed:.2f}s")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--workers",
        type=_positive_int,
        default=_default_workers(),
        help="Number of parallel worker processes (default: min(cpu_count, 4)).",
    )
    parser.add_argument(
        "--coverage",
        action="store_true",
        help="Collect coverage shards in an isolated temp dir and run coverage combine/report.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print LPT-scheduled test units and exit without running tests.",
    )
    parser.add_argument(
        "--split-threshold",
        type=_positive_int,
        default=DEFAULT_SPLIT_THRESHOLD,
        help=f"Split modules/classes with more than N tests (default: {DEFAULT_SPLIT_THRESHOLD}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _ensure_import_paths(ROOT)
    units = discover_test_units(split_threshold=args.split_threshold)
    if args.list:
        _print_unit_list(units)
        return 0

    started = time.monotonic()
    results, exit_code = execute_units(
        units,
        workers=args.workers,
        coverage=args.coverage,
        root=ROOT,
    )
    elapsed = time.monotonic() - started
    _print_run_summary(results, elapsed)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
