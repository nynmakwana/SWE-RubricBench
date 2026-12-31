from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class RubricCriterion(BaseModel):
    id: str
    points: float = Field(gt=0)
    description: str
    test: str | None = None
    check: str | None = None
    anti_gaming_gate: bool = False

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "RubricCriterion":
        if bool(self.test) == bool(self.check):
            raise ValueError(f"Criterion {self.id!r} must specify exactly one of 'test' or 'check'")
        return self


class RubricCategory(BaseModel):
    id: str
    label: str
    weight: float = Field(gt=0)
    criteria: list[RubricCriterion]

    @model_validator(mode="after")
    def _points_match_weight(self) -> "RubricCategory":
        total = round(sum(c.points for c in self.criteria), 4)
        if abs(total - self.weight) > 1e-3:
            raise ValueError(
                f"Category {self.id!r} criteria sum to {total}, expected weight {self.weight}"
            )
        return self


class Rubric(BaseModel):
    task_id: str
    title: str
    difficulty: str
    allowed_files: list[str]
    max_changed_files: int = Field(ge=1)
    max_diff_lines: int = Field(ge=1)
    categories: list[RubricCategory]

    @model_validator(mode="after")
    def _weights_sum_to_100(self) -> "Rubric":
        total = round(sum(c.weight for c in self.categories), 4)
        if abs(total - 100.0) > 1e-3:
            raise ValueError(f"Rubric {self.task_id!r} weights sum to {total}, expected 100.0")
        return self


class TestOutcome(BaseModel):
    nodeid: str
    suite: Literal["fail_to_pass", "pass_to_pass"]
    passed: bool
    message: str = ""
    duration_ms: float = 0.0


class AntiGamingReport(BaseModel):
    clean: bool = True
    touched_files: list[str] = Field(default_factory=list)
    diff_lines: int = 0
    forbidden_files_touched: list[str] = Field(default_factory=list)
    out_of_scope_files: list[str] = Field(default_factory=list)
    flagged_patterns: list[str] = Field(default_factory=list)
    syntax_errors: list[str] = Field(default_factory=list)
    quality_points: float = 0.0
    notes: list[str] = Field(default_factory=list)


class CategoryScore(BaseModel):
    id: str
    label: str
    earned: float
    possible: float


class TaskResult(BaseModel):
    task_id: str
    model: str
    backend: str
    dry_run: bool = False
    patch_applied: bool
    score: float
    max_score: float = 100.0
    passed_all_tests: bool = False
    categories: list[CategoryScore] = Field(default_factory=list)
    tests: list[TestOutcome] = Field(default_factory=list)
    anti_gaming: AntiGamingReport = Field(default_factory=AntiGamingReport)
    failure_tags: list[str] = Field(default_factory=list)
    latency_seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    error: str | None = None


class ModelSummary(BaseModel):
    model: str
    dry_run: bool
    tasks_run: int
    mean_score: float
    pass_rate: float
    fail_to_pass_rate: float
    pass_to_pass_rate: float
    total_latency_seconds: float
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    failure_taxonomy: dict[str, int] = Field(default_factory=dict)


class BenchmarkReport(BaseModel):
    benchmark: str = "SWE-RubricBench"
    generated_at: str
    backend: str
    mode: Literal["dry-run", "live", "mixed"]
    task_ids: list[str]
    summaries: list[ModelSummary]
    results: list[TaskResult]


def load_rubric(task_dir: Path) -> Rubric:
    rubric_path = task_dir / "rubric.json"
    data = json.loads(rubric_path.read_text(encoding="utf-8"))
    return Rubric.model_validate(data)
