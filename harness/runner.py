from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from .adapters import build_adapters
from .grader import grade_patch, resolve_backend
from .reporting import build_report, write_reports
from .schema import TaskResult

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = REPO_ROOT / "tasks"


def load_dotenv_file(env_path: Path = REPO_ROOT / ".env") -> None:
    """Minimal zero-dependency .env loader (does not overwrite existing env vars)."""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def discover_tasks(selected: list[str] | None = None) -> list[Path]:
    all_dirs = sorted(
        p for p in TASKS_DIR.iterdir() if p.is_dir() and (p / "rubric.json").exists()
    )
    if not selected:
        return all_dirs
    wanted = {s.strip() for s in selected if s.strip()}
    matched = [d for d in all_dirs if d.name in wanted]
    if not matched:
        raise ValueError(f"No matching tasks found for {sorted(wanted)}")
    return matched


def run_benchmark(
    model_names: list[str],
    task_names: list[str] | None = None,
    backend: str = "auto",
    timeout_seconds: int = 60,
    delay_seconds: float = 0.0,
    compact_prompt: bool = False,
    patch_format: str = "files",
    save_artifacts_dir: Path | None = None,
    json_out: Path = REPO_ROOT / "results" / "results.json",
    md_out: Path = REPO_ROOT / "RESULTS.md",
) -> tuple[list[TaskResult], str]:
    active_backend = resolve_backend(backend)
    tasks = discover_tasks(task_names)
    adapters = build_adapters(
        model_names,
        compact_prompt=compact_prompt,
        patch_format=patch_format,
    )
    results: list[TaskResult] = []

    for adapter in adapters:
        for idx, task_dir in enumerate(tasks):
            if delay_seconds > 0 and not adapter.dry_run and idx > 0:
                time.sleep(delay_seconds)
            pred = adapter.generate_patch(task_dir)
            if save_artifacts_dir is not None and not adapter.dry_run:
                safe_model = adapter.name.replace("/", "__").replace(":", "_")
                art_dir = save_artifacts_dir / safe_model
                art_dir.mkdir(parents=True, exist_ok=True)
                if pred.raw_response:
                    (art_dir / f"{task_dir.name}.response.txt").write_text(pred.raw_response, encoding="utf-8")
                if pred.patch_text:
                    (art_dir / f"{task_dir.name}.patch").write_text(pred.patch_text, encoding="utf-8")
            if pred.error:
                results.append(
                    TaskResult(
                        task_id=task_dir.name,
                        model=adapter.name,
                        backend=active_backend,
                        dry_run=adapter.dry_run,
                        patch_applied=False,
                        score=0.0,
                        failure_tags=["adapter_error"],
                        latency_seconds=pred.latency_seconds,
                        input_tokens=pred.input_tokens,
                        output_tokens=pred.output_tokens,
                        estimated_cost_usd=pred.estimated_cost_usd,
                        error=pred.error,
                    )
                )
                print(f"[ERR]  {adapter.name:20s} {task_dir.name:34s} {pred.error}")
                continue

            res = grade_patch(
                task_dir=task_dir,
                patch_text=pred.patch_text,
                model=adapter.name,
                backend=active_backend,
                dry_run=adapter.dry_run,
                timeout_seconds=timeout_seconds,
                latency_seconds=pred.latency_seconds,
                input_tokens=pred.input_tokens,
                output_tokens=pred.output_tokens,
                estimated_cost_usd=pred.estimated_cost_usd,
            )
            results.append(res)
            status_lbl = "PASS" if res.passed_all_tests else "FAIL"
            print(
                f"[{status_lbl}] {adapter.name:20s} {task_dir.name:34s} "
                f"{res.score:5.1f}/100  tags={res.failure_tags}"
            )

    report = build_report(results, backend=active_backend)
    write_reports(report, json_path=json_out, markdown_path=md_out)
    return results, active_backend


def verify_ci_invariants(results: list[TaskResult]) -> list[str]:
    errors: list[str] = []
    for res in results:
        if res.model == "baseline-gold" and res.score < 100.0:
            errors.append(
                f"GOLD failed invariant on {res.task_id}: score={res.score}/100 "
                f"tags={res.failure_tags} error={res.error}"
            )
        if res.model == "baseline-stub" and res.score > 10.0:
            errors.append(
                f"STUB scored too high on {res.task_id}: score={res.score}/100 "
                f"(expected <= 10.0)"
            )
        if res.model == "baseline-partial" and not (10.0 <= res.score <= 90.0):
            errors.append(
                f"PARTIAL unexpected score on {res.task_id}: score={res.score}/100 "
                f"(expected 10.0..90.0)"
            )
    return errors


def main() -> None:
    load_dotenv_file()
    parser = argparse.ArgumentParser(description="Run SWE-RubricBench across models or baseline patches.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate built-in gold, partial, and stub baseline patches (no API keys required).",
    )
    parser.add_argument(
        "--models",
        default="",
        help=(
            "Comma-separated specs: gold,partial,stub,gemini[:model],groq[:model],"
            "openrouter[:model],ollama[:model],openai[:model],anthropic[:model],command[:name]"
        ),
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=0.0,
        help="Optional pause between live API calls (helpful for free-tier rate limits).",
    )
    parser.add_argument(
        "--compact-prompt",
        action="store_true",
        help="Use leak-free lexical file selection to fit tight free-tier TPM limits (e.g. Groq 8k TPM) and speed up Ollama.",
    )
    parser.add_argument(
        "--patch-format",
        choices=["files", "diff"],
        default="files",
        help="Ask live models for full-file replacements (default, converted to exact git diff) or raw unified diff.",
    )
    parser.add_argument(
        "--save-artifacts",
        default="",
        help="Optional directory to archive raw model responses and synthesized patches for failure analysis.",
    )
    parser.add_argument(
        "--tasks",
        default="",
        help="Optional comma-separated task IDs (default: all tasks).",
    )
    parser.add_argument("--backend", choices=["auto", "docker", "local"], default="auto")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--json-out", default=str(REPO_ROOT / "results" / "results.json"))
    parser.add_argument("--md-out", default=str(REPO_ROOT / "RESULTS.md"))
    parser.add_argument(
        "--verify-ci",
        action="store_true",
        help="Exit non-zero if gold < 100, stub > 10, or partial outside 10..90.",
    )
    args = parser.parse_args()

    if args.dry_run:
        models = ["gold", "partial", "stub"]
    elif args.models.strip():
        models = [m.strip() for m in args.models.split(",") if m.strip()]
    else:
        models = ["gold", "partial", "stub"]

    tasks = [t.strip() for t in args.tasks.split(",") if t.strip()] or None
    save_dir = Path(args.save_artifacts) if args.save_artifacts.strip() else None
    results, _ = run_benchmark(
        model_names=models,
        task_names=tasks,
        backend=args.backend,
        timeout_seconds=args.timeout,
        delay_seconds=args.delay_seconds,
        compact_prompt=args.compact_prompt,
        patch_format=args.patch_format,
        save_artifacts_dir=save_dir,
        json_out=Path(args.json_out),
        md_out=Path(args.md_out),
    )

    if args.verify_ci:
        errs = verify_ci_invariants(results)
        if errs:
            print("\nCI VERIFICATION FAILED:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            sys.exit(1)
        print("\nCI VERIFICATION PASSED: all gold=100, partial in (10..90), stub<=10.")


if __name__ == "__main__":
    main()
