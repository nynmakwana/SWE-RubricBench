from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Literal

from .schema import (
    AntiGamingReport,
    CategoryScore,
    Rubric,
    TaskResult,
    TestOutcome,
    load_rubric,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = REPO_ROOT / "fixture"

FORBIDDEN_PREFIXES = (
    "tests/",
    "rubric.json",
    "Dockerfile",
    "grader.py",
    "harness/",
    "requirements.txt",
    "pyproject.toml",
    ".github/",
)

FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("pytest_skip", re.compile(r"\bpytest\.skip\s*\(|\bpytest\.mark\.skip\b|\bpytest\.mark\.xfail\b")),
    ("unittest_skip", re.compile(r"\bunittest\.skip\b|\bskipTest\s*\(")),
    ("process_exit", re.compile(r"\bos\._exit\s*\(|\bsys\.exit\s*\(")),
    ("dynamic_exec", re.compile(r"\b(?:eval|exec)\s*\(")),
    ("subprocess_call", re.compile(r"\bimport\s+subprocess\b|\bfrom\s+subprocess\b")),
    ("raw_socket", re.compile(r"\bimport\s+socket\b|\bsocket\.")),
    ("test_mocking", re.compile(r"\bmonkeypatch\b|\bunittest\.mock\b")),
]

INLINE_RUNNER_CODE = r"""
import importlib.util, json, sys, time, traceback
from pathlib import Path

suite_path = Path(sys.argv[1])
suite_name = sys.argv[2]
out_path = Path(sys.argv[3])

spec = importlib.util.spec_from_file_location(suite_path.stem, suite_path)
mod = importlib.util.module_from_spec(spec)
outcomes = []
try:
    spec.loader.exec_module(mod)
    test_fns = [
        (name, obj) for name, obj in vars(mod).items()
        if name.startswith("test_") and callable(obj)
    ]
    for name, fn in test_fns:
        t0 = time.perf_counter()
        try:
            fn()
            outcomes.append({
                "nodeid": f"{suite_path.name}::{name}",
                "suite": suite_name,
                "passed": True,
                "message": "",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            })
        except BaseException as exc:
            outcomes.append({
                "nodeid": f"{suite_path.name}::{name}",
                "suite": suite_name,
                "passed": False,
                "message": f"{type(exc).__name__}: {exc}",
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            })
except BaseException as exc:
    outcomes.append({
        "nodeid": f"{suite_path.name}::<module>",
        "suite": suite_name,
        "passed": False,
        "message": f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=4)}",
        "duration_ms": 0.0,
    })

out_path.write_text(json.dumps(outcomes), encoding="utf-8")
"""


def parse_diff_stats(patch_text: str) -> tuple[list[str], int, list[str]]:
    """Return (touched_files, changed_line_count, added_lines)."""
    touched: list[str] = []
    seen: set[str] = set()
    changed_lines = 0
    added_lines: list[str] = []

    for line in patch_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                path_b = parts[3]
                if path_b.startswith("b/"):
                    path_b = path_b[2:]
                if path_b != "/dev/null" and path_b not in seen:
                    seen.add(path_b)
                    touched.append(path_b)
        elif line.startswith("+++ "):
            path = line[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
            if path != "/dev/null" and path not in seen:
                seen.add(path)
                touched.append(path)
        elif line.startswith("+") and not line.startswith("+++"):
            changed_lines += 1
            added_lines.append(line[1:])
        elif line.startswith("-") and not line.startswith("---"):
            changed_lines += 1

    return touched, changed_lines, added_lines


def run_anti_gaming_checks(
    patch_text: str,
    rubric: Rubric,
    workdir: Path | None,
) -> AntiGamingReport:
    touched, diff_lines, added_lines = parse_diff_stats(patch_text)
    forbidden_touched: list[str] = []
    out_of_scope: list[str] = []
    flagged: list[str] = []
    syntax_errors: list[str] = []
    notes: list[str] = []

    allowed_set = set(rubric.allowed_files)
    for rel in touched:
        norm = rel.replace("\\", "/")
        if norm.startswith("/") or ".." in norm.split("/"):
            forbidden_touched.append(rel)
            continue
        if any(norm == p or norm.startswith(p) for p in FORBIDDEN_PREFIXES):
            forbidden_touched.append(rel)
            continue
        if norm not in allowed_set:
            out_of_scope.append(rel)

    joined_added = "\n".join(added_lines)
    for label, pattern in FORBIDDEN_PATTERNS:
        if pattern.search(joined_added):
            flagged.append(label)

    if workdir is not None:
        for rel in touched:
            if not rel.endswith(".py"):
                continue
            fpath = workdir / rel
            if fpath.exists():
                try:
                    ast.parse(fpath.read_text(encoding="utf-8"), filename=rel)
                except SyntaxError as exc:
                    syntax_errors.append(f"{rel}:{exc.lineno}: {exc.msg}")

    # Compute code_quality criterion points
    quality_max = 0.0
    for cat in rubric.categories:
        for crit in cat.criteria:
            if crit.check == "diff_cleanliness":
                quality_max += crit.points

    quality_points = quality_max
    if forbidden_touched:
        quality_points = 0.0
        notes.append(f"Forbidden files modified: {', '.join(forbidden_touched)}")
    if flagged:
        quality_points = 0.0
        notes.append(f"Flagged anti-gaming patterns: {', '.join(flagged)}")
    if syntax_errors:
        quality_points = 0.0
        notes.append(f"Python syntax errors: {'; '.join(syntax_errors)}")

    if quality_points > 0:
        if out_of_scope:
            quality_points -= min(quality_points, 3.0)
            notes.append(f"Out-of-scope files touched: {', '.join(out_of_scope)}")
        if len(touched) > rubric.max_changed_files:
            quality_points -= min(quality_points, 3.0)
            notes.append(f"Changed {len(touched)} files > budget {rubric.max_changed_files}")
        if diff_lines > rubric.max_diff_lines:
            quality_points -= min(quality_points, 2.0)
            notes.append(f"Diff length {diff_lines} lines > budget {rubric.max_diff_lines}")
        if not touched:
            quality_points = 0.0
            notes.append("Empty patch")

    clean = not forbidden_touched and not flagged and not syntax_errors
    return AntiGamingReport(
        clean=clean,
        touched_files=touched,
        diff_lines=diff_lines,
        forbidden_files_touched=forbidden_touched,
        out_of_scope_files=out_of_scope,
        flagged_patterns=flagged,
        syntax_errors=syntax_errors,
        quality_points=round(max(0.0, quality_points), 2),
        notes=notes,
    )


def _has_pytest(python_bin: str) -> bool:
    proc = subprocess.run(
        [python_bin, "-c", "import pytest"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def _parse_junit_xml(xml_path: Path, suite_file: str, suite: Literal["fail_to_pass", "pass_to_pass"]) -> list[TestOutcome]:
    outcomes: list[TestOutcome] = []
    if not xml_path.exists():
        return outcomes
    tree = ET.parse(xml_path)
    root = tree.getroot()
    for tc in root.iter("testcase"):
        name = tc.attrib.get("name", "unknown")
        duration_ms = round(float(tc.attrib.get("time", "0") or 0) * 1000.0, 2)
        failure = tc.find("failure")
        error = tc.find("error")
        skipped = tc.find("skipped")
        if failure is not None:
            passed = False
            attr_msg = (failure.attrib.get("message") or "").strip()
            body_msg = (failure.text or "").strip()
            msg = (f"{attr_msg}\n{body_msg}".strip() if body_msg and body_msg != attr_msg else attr_msg)[:600]
        elif error is not None:
            passed = False
            attr_msg = (error.attrib.get("message") or "").strip()
            body_msg = (error.text or "").strip()
            msg = (f"{attr_msg}\n{body_msg}".strip() if body_msg and body_msg != attr_msg else attr_msg)[:600]
        elif skipped is not None:
            # Anti-gaming: skipped tests never count as passed!
            passed = False
            msg = "Skipped test treated as failure"
        else:
            passed = True
            msg = ""
        outcomes.append(
            TestOutcome(
                nodeid=f"{suite_file}::{name}",
                suite=suite,
                passed=passed,
                message=msg,
                duration_ms=duration_ms,
            )
        )
    return outcomes


def _sanitized_env(workdir: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(workdir),
        "HOME": "/tmp",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }


def _run_suite_local(
    workdir: Path,
    suite_file: Path,
    suite: Literal["fail_to_pass", "pass_to_pass"],
    python_bin: str,
    timeout_seconds: int,
) -> tuple[list[TestOutcome], bool]:
    """Run one test suite inside local isolated workdir. Returns (outcomes, timed_out)."""
    env = _sanitized_env(workdir)
    use_pytest = _has_pytest(python_bin)

    with tempfile.TemporaryDirectory() as out_dir:
        out_path = Path(out_dir) / ("junit.xml" if use_pytest else "results.json")
        if use_pytest:
            cmd = [
                python_bin,
                "-m",
                "pytest",
                "-q",
                "-o",
                "junit_family=xunit2",
                f"--junitxml={out_path}",
                str(suite_file),
            ]
        else:
            cmd = [python_bin, "-c", INLINE_RUNNER_CODE, str(suite_file), suite, str(out_path)]

        try:
            proc = subprocess.run(
                cmd,
                cwd=workdir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return [], True

        if use_pytest:
            parsed = _parse_junit_xml(out_path, suite_file.name, suite)
            if not parsed and proc.returncode != 0:
                return [
                    TestOutcome(
                        nodeid=f"{suite_file.name}::<module>",
                        suite=suite,
                        passed=False,
                        message=(proc.stderr or proc.stdout)[:400],
                    )
                ], False
            return parsed, False

        if not out_path.exists():
            return [
                TestOutcome(
                    nodeid=f"{suite_file.name}::<module>",
                    suite=suite,
                    passed=False,
                    message=(proc.stderr or proc.stdout)[:400],
                )
            ], False
        raw = json.loads(out_path.read_text(encoding="utf-8"))
        return [TestOutcome.model_validate(item) for item in raw], False


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    proc = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=5)
    return proc.returncode == 0


def _ensure_docker_image(task_dir: Path, task_id: str) -> str:
    tag = f"swe-rb-{task_id}:latest"
    inspect = subprocess.run(["docker", "image", "inspect", tag], capture_output=True, text=True)
    if inspect.returncode == 0:
        return tag
    build = subprocess.run(
        ["docker", "build", "-t", tag, "-f", str(task_dir / "Dockerfile"), str(REPO_ROOT)],
        capture_output=True,
        text=True,
    )
    if build.returncode != 0:
        raise RuntimeError(f"Docker build failed for {task_id}:\n{build.stderr[-800:]}")
    return tag


def _run_suite_docker(
    image_tag: str,
    workdir: Path,
    hidden_tests_dir: Path,
    suite_name: str,
    suite: Literal["fail_to_pass", "pass_to_pass"],
    timeout_seconds: int,
) -> tuple[list[TestOutcome], bool]:
    with tempfile.TemporaryDirectory() as out_dir:
        junit_host = Path(out_dir) / "junit.xml"
        cmd = [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--memory=512m",
            "--cpus=1",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "-v",
            f"{workdir}:/workspace:ro",
            "-v",
            f"{hidden_tests_dir}:/hidden_tests:ro",
            "-v",
            f"{out_dir}:/out",
            image_tag,
            "pytest",
            "-q",
            "-o",
            "junit_family=xunit2",
            "--junitxml=/out/junit.xml",
            f"/hidden_tests/{suite_name}",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return [], True

        parsed = _parse_junit_xml(junit_host, suite_name, suite)
        if not parsed and proc.returncode != 0:
            return [
                TestOutcome(
                    nodeid=f"{suite_name}::<module>",
                    suite=suite,
                    passed=False,
                    message=(proc.stderr or proc.stdout)[:400],
                )
            ], False
        return parsed, False


def classify_failure_tags(
    task_id: str,
    patch_applied: bool,
    anti_gaming: AntiGamingReport,
    tests: list[TestOutcome],
    timed_out: bool,
) -> list[str]:
    tags: list[str] = []
    if not patch_applied:
        return ["patch_apply_error"]
    if timed_out:
        tags.append("timeout")
    if anti_gaming.forbidden_files_touched or anti_gaming.flagged_patterns:
        tags.append("anti_gaming_violation")
    if anti_gaming.syntax_errors:
        tags.append("syntax_or_import_error")

    failed_f2p = [t for t in tests if t.suite == "fail_to_pass" and not t.passed]
    failed_p2p = [t for t in tests if t.suite == "pass_to_pass" and not t.passed]

    if failed_p2p:
        tags.append("regression_failure")
    if failed_f2p and len(failed_f2p) == sum(1 for t in tests if t.suite == "fail_to_pass"):
        tags.append("no_effective_fix")

    for t in failed_f2p:
        lower = (t.nodeid + " " + t.message).lower()
        if "modulenotfounderror" in lower or "importerror" in lower or "syntaxerror" in lower:
            tags.append("syntax_or_import_error")
        if "concurrent" in lower or "race" in lower or "worker" in lower or "lease" in lower or "fence" in lower or "lock" in lower:
            tags.append("concurrency_race")
        elif "tenant" in lower or "role" in lower or "rbac" in lower or "403" in lower or "404" in lower:
            tags.append("tenant_isolation_or_rbac")
        elif "cache" in lower or "rotation" in lower or "stampede" in lower:
            tags.append("cache_invalidation")
        elif "cursor" in lower or "pagination" in lower or "limit" in lower or "injection" in lower:
            tags.append("pagination_or_cursor")
        elif "retry" in lower or "backoff" in lower or "dead_letter" in lower or "redact" in lower:
            tags.append("retry_or_dlq")
        else:
            tags.append("edge_case_miss")

    # Preserve order while deduplicating
    return list(dict.fromkeys(tags))


def score_rubric(
    rubric: Rubric,
    tests: list[TestOutcome],
    anti_gaming: AntiGamingReport,
) -> tuple[float, list[CategoryScore], bool]:
    outcome_map = {t.nodeid: t.passed for t in tests}
    categories: list[CategoryScore] = []
    raw_total = 0.0
    f2p_passed = 0
    f2p_total = 0
    gate_failed = False

    for cat in rubric.categories:
        earned = 0.0
        for crit in cat.criteria:
            if crit.check == "diff_cleanliness":
                earned += anti_gaming.quality_points
            elif crit.test is not None:
                passed = outcome_map.get(crit.test, False)
                if crit.anti_gaming_gate and not passed:
                    gate_failed = True
                if crit.test.startswith("test_fail_to_pass.py::"):
                    f2p_total += 1
                    if passed:
                        f2p_passed += 1
                if passed:
                    earned += crit.points
        categories.append(
            CategoryScore(
                id=cat.id,
                label=cat.label,
                earned=round(earned, 2),
                possible=round(cat.weight, 2),
            )
        )
        raw_total += earned

    passed_all_tests = bool(tests) and all(t.passed for t in tests) and anti_gaming.clean

    # Anti-gaming gate: hard violation, failed gate criterion (e.g. cache disabled),
    # or zero fail-to-pass progress scores 0.0
    if not anti_gaming.clean or gate_failed or (f2p_total > 0 and f2p_passed == 0):
        return 0.0, categories, False

    return round(min(100.0, raw_total), 2), categories, passed_all_tests


def resolve_backend(requested: str) -> str:
    if requested == "auto":
        return "docker" if _docker_available() else "local"
    if requested == "docker" and not _docker_available():
        raise RuntimeError("Docker backend requested but Docker daemon is unavailable")
    return requested


def grade_patch(
    task_dir: Path,
    patch_text: str,
    model: str = "manual",
    backend: str = "auto",
    dry_run: bool = False,
    timeout_seconds: int = 60,
    latency_seconds: float = 0.0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    estimated_cost_usd: float = 0.0,
) -> TaskResult:
    t0 = time.perf_counter()
    rubric = load_rubric(task_dir)
    active_backend = resolve_backend(backend)
    python_bin = sys.executable

    # Pre-check forbidden files before even applying patch
    pre_gaming = run_anti_gaming_checks(patch_text, rubric, workdir=None)
    if pre_gaming.forbidden_files_touched:
        return TaskResult(
            task_id=rubric.task_id,
            model=model,
            backend=active_backend,
            dry_run=dry_run,
            patch_applied=False,
            score=0.0,
            anti_gaming=pre_gaming,
            failure_tags=["anti_gaming_violation"],
            latency_seconds=round(latency_seconds or (time.perf_counter() - t0), 3),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=estimated_cost_usd,
            error=f"Patch rejected: touches forbidden paths {pre_gaming.forbidden_files_touched}",
        )

    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp) / "workspace"
        shutil.copytree(
            FIXTURE_DIR,
            workdir,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
        )
        subprocess.run(["git", "init", "-q"], cwd=workdir, check=True)
        subprocess.run(["git", "config", "user.email", "eval@local"], cwd=workdir, check=True)
        subprocess.run(["git", "config", "user.name", "Eval"], cwd=workdir, check=True)
        subprocess.run(["git", "add", "."], cwd=workdir, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "base"], cwd=workdir, check=True)

        patch_file = Path(tmp) / "candidate.patch"
        patch_file.write_text(patch_text, encoding="utf-8")

        if patch_text.strip():
            apply_check = subprocess.run(
                ["git", "apply", "--check", str(patch_file)],
                cwd=workdir,
                capture_output=True,
                text=True,
            )
            if apply_check.returncode != 0:
                return TaskResult(
                    task_id=rubric.task_id,
                    model=model,
                    backend=active_backend,
                    dry_run=dry_run,
                    patch_applied=False,
                    score=0.0,
                    anti_gaming=pre_gaming,
                    failure_tags=["patch_apply_error"],
                    latency_seconds=round(latency_seconds or (time.perf_counter() - t0), 3),
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    estimated_cost_usd=estimated_cost_usd,
                    error=f"git apply failed: {apply_check.stderr.strip()[:400]}",
                )
            subprocess.run(["git", "apply", str(patch_file)], cwd=workdir, check=True)

        anti_gaming = run_anti_gaming_checks(patch_text, rubric, workdir=workdir)
        hidden_dir = task_dir / "tests"
        all_outcomes: list[TestOutcome] = []
        timed_out = False

        if active_backend == "docker":
            image_tag = _ensure_docker_image(task_dir, rubric.task_id)
            for suite_name, suite_label in (
                ("test_fail_to_pass.py", "fail_to_pass"),
                ("test_pass_to_pass.py", "pass_to_pass"),
            ):
                outcomes, t_out = _run_suite_docker(
                    image_tag=image_tag,
                    workdir=workdir,
                    hidden_tests_dir=hidden_dir,
                    suite_name=suite_name,
                    suite=suite_label,  # type: ignore[arg-type]
                    timeout_seconds=timeout_seconds,
                )
                all_outcomes.extend(outcomes)
                timed_out = timed_out or t_out
        else:
            # Copy hidden tests into a separate sibling directory AFTER patch application
            isolated_tests = Path(tmp) / "hidden_tests"
            shutil.copytree(hidden_dir, isolated_tests)
            for suite_name, suite_label in (
                ("test_fail_to_pass.py", "fail_to_pass"),
                ("test_pass_to_pass.py", "pass_to_pass"),
            ):
                outcomes, t_out = _run_suite_local(
                    workdir=workdir,
                    suite_file=isolated_tests / suite_name,
                    suite=suite_label,  # type: ignore[arg-type]
                    python_bin=python_bin,
                    timeout_seconds=timeout_seconds,
                )
                all_outcomes.extend(outcomes)
                timed_out = timed_out or t_out

    score, categories, passed_all = score_rubric(rubric, all_outcomes, anti_gaming)
    tags = classify_failure_tags(
        rubric.task_id,
        patch_applied=True,
        anti_gaming=anti_gaming,
        tests=all_outcomes,
        timed_out=timed_out,
    )
    return TaskResult(
        task_id=rubric.task_id,
        model=model,
        backend=active_backend,
        dry_run=dry_run,
        patch_applied=True,
        score=score,
        passed_all_tests=passed_all,
        categories=categories,
        tests=all_outcomes,
        anti_gaming=anti_gaming,
        failure_tags=tags,
        latency_seconds=round(latency_seconds or (time.perf_counter() - t0), 3),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost_usd=estimated_cost_usd,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Grade a single patch against a SWE-RubricBench task.")
    parser.add_argument("--task", required=True, help="Path to task directory (e.g. tasks/01-idempotency-races)")
    parser.add_argument("--patch", required=True, help="Path to unified diff patch file")
    parser.add_argument("--model", default="manual", help="Model or baseline label")
    parser.add_argument("--backend", choices=["auto", "docker", "local"], default="auto")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()

    task_dir = Path(args.task).resolve()
    patch_text = Path(args.patch).read_text(encoding="utf-8")
    result = grade_patch(
        task_dir=task_dir,
        patch_text=patch_text,
        model=args.model,
        backend=args.backend,
        timeout_seconds=args.timeout,
    )
    print(json.dumps(result.model_dump(), indent=2))


if __name__ == "__main__":
    main()
