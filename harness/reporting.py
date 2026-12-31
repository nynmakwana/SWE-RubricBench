from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .schema import BenchmarkReport, ModelSummary, TaskResult


def summarize_results(results: list[TaskResult]) -> list[ModelSummary]:
    by_model: dict[str, list[TaskResult]] = {}
    for r in results:
        by_model.setdefault(r.model, []).append(r)

    summaries: list[ModelSummary] = []
    for model, items in by_model.items():
        n = len(items)
        mean_score = sum(r.score for r in items) / n if n else 0.0
        pass_rate = sum(1 for r in items if r.passed_all_tests and r.patch_applied) / n if n else 0.0

        f2p = [t for r in items for t in r.tests if t.suite == "fail_to_pass"]
        p2p = [t for r in items for t in r.tests if t.suite == "pass_to_pass"]
        f2p_rate = sum(1 for t in f2p if t.passed) / len(f2p) if f2p else 0.0
        p2p_rate = sum(1 for t in p2p if t.passed) / len(p2p) if p2p else 0.0

        tag_counts: Counter[str] = Counter()
        for r in items:
            for tag in r.failure_tags:
                tag_counts[tag] += 1

        summaries.append(
            ModelSummary(
                model=model,
                dry_run=all(r.dry_run for r in items),
                tasks_run=n,
                mean_score=round(mean_score, 2),
                pass_rate=round(pass_rate, 4),
                fail_to_pass_rate=round(f2p_rate, 4),
                pass_to_pass_rate=round(p2p_rate, 4),
                total_latency_seconds=round(sum(r.latency_seconds for r in items), 3),
                total_input_tokens=sum(r.input_tokens for r in items),
                total_output_tokens=sum(r.output_tokens for r in items),
                total_cost_usd=round(sum(r.estimated_cost_usd for r in items), 5),
                failure_taxonomy=dict(tag_counts.most_common()),
            )
        )

    summaries.sort(key=lambda s: s.mean_score, reverse=True)
    return summaries


def build_report(results: list[TaskResult], backend: str) -> BenchmarkReport:
    task_ids = sorted({r.task_id for r in results})
    summaries = summarize_results(results)
    if results and all(r.dry_run for r in results):
        mode = "dry-run"
    elif results and any(r.dry_run for r in results):
        mode = "mixed"
    else:
        mode = "live"

    return BenchmarkReport(
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        backend=backend,
        mode=mode,
        task_ids=task_ids,
        summaries=summaries,
        results=results,
    )


def render_markdown(report: BenchmarkReport) -> str:
    lines: list[str] = []
    lines.append("# SWE-RubricBench Results")
    lines.append("")
    if report.mode == "dry-run":
        lines.append(
            "> **Dry-run calibration report** — generated from verified reference patches "
            "(`gold`, `partial`, `stub`) to validate grader discrimination across the full 0–100 rubric. "
            "Run `python -m harness.runner --models anthropic,openai,gemini` with API keys for live model scores."
        )
        lines.append("")

    lines.append(f"- **Generated:** `{report.generated_at}`")
    lines.append(f"- **Execution backend:** `{report.backend}`")
    lines.append(f"- **Tasks evaluated:** `{len(report.task_ids)}`")
    lines.append(f"- **Mode:** `{report.mode}`")
    lines.append("")

    # Leaderboard
    lines.append("## Leaderboard")
    lines.append("")
    lines.append("| Rank | Agent / Baseline | Mean Score | Full Pass Rate | Fail→Pass | Pass→Pass | Latency (s) | Tokens (in/out) | Est. Cost |")
    lines.append("|---:|---|---:|---:|---:|---:|---:|---:|---:|")
    for idx, s in enumerate(report.summaries, start=1):
        label = f"`{s.model}`" + (" *(baseline)*" if s.dry_run else "")
        cost = "—" if s.dry_run else f"${s.total_cost_usd:.4f}"
        tokens = "—" if s.dry_run else f"{s.total_input_tokens:,}/{s.total_output_tokens:,}"
        latency = "—" if s.dry_run else f"{s.total_latency_seconds:.2f}"
        lines.append(
            f"| {idx} | {label} | **{s.mean_score:.1f}/100** | "
            f"{s.pass_rate * 100:.0f}% | {s.fail_to_pass_rate * 100:.0f}% | "
            f"{s.pass_to_pass_rate * 100:.0f}% | {latency} | "
            f"{tokens} | {cost} |"
        )
    lines.append("")

    # Per-task matrix
    lines.append("## Per-Task Rubric Scores (0–100)")
    lines.append("")
    model_order = [s.model for s in report.summaries]
    header = "| Task | " + " | ".join(f"`{m}`" for m in model_order) + " |"
    sep = "|---|" + "|".join("---:" for _ in model_order) + "|"
    lines.append(header)
    lines.append(sep)

    lookup = {(r.task_id, r.model): r for r in report.results}
    for task_id in report.task_ids:
        cells = []
        for m in model_order:
            res = lookup.get((task_id, m))
            if res is None:
                cells.append("—")
            else:
                marker = " ✅" if res.passed_all_tests and res.score >= 99.9 else ""
                cells.append(f"{res.score:.1f}{marker}")
        lines.append(f"| `{task_id}` | " + " | ".join(cells) + " |")
    lines.append("")

    # Category breakdown per model
    lines.append("## Rubric Category Averages")
    lines.append("")
    cat_ids: list[tuple[str, str]] = []
    seen_cats: set[str] = set()
    for r in report.results:
        for c in r.categories:
            if c.id not in seen_cats:
                seen_cats.add(c.id)
                cat_ids.append((c.id, c.label))

    lines.append("| Category | " + " | ".join(f"`{m}`" for m in model_order) + " |")
    lines.append("|---|" + "|".join("---:" for _ in model_order) + "|")
    for cid, clabel in cat_ids:
        cells = []
        for m in model_order:
            items = [c for r in report.results if r.model == m for c in r.categories if c.id == cid]
            if not items:
                cells.append("—")
            else:
                earned = sum(c.earned for c in items) / len(items)
                possible = sum(c.possible for c in items) / len(items)
                cells.append(f"{earned:.1f}/{possible:.0f}")
        lines.append(f"| {clabel} | " + " | ".join(cells) + " |")
    lines.append("")

    # Failure taxonomy
    all_tags: Counter[str] = Counter()
    for s in report.summaries:
        for tag, count in s.failure_taxonomy.items():
            all_tags[tag] += count
    lines.append("## Failure Taxonomy")
    lines.append("")
    if not all_tags:
        lines.append("No failure tags recorded.")
    else:
        lines.append("| Tag | Occurrences |")
        lines.append("|---|---:|")
        for tag, count in all_tags.most_common():
            lines.append(f"| `{tag}` | {count} |")
    lines.append("")
    return "\n".join(lines)


def write_reports(report: BenchmarkReport, json_path: Path, markdown_path: Path) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report.model_dump(), indent=2) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
