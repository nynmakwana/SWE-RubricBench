# SWE-RubricBench

[![Verify SWE-RubricBench Tasks](https://github.com/nynmakwana/SWE-RubricBench/actions/workflows/verify-tasks.yml/badge.svg)](https://github.com/nynmakwana/SWE-RubricBench/actions/workflows/verify-tasks.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A small, deeply hand-crafted, long-horizon software engineering evaluation benchmark modeled after research SWE evals — pairing **SWE-bench-style isolated patch grading** with **weighted 0–100 numerical rubrics**, anti-gaming gates, and structured failure taxonomy reporting.

> Binary `pass@1` hides the difference between a model that writes zero working code (`0/100`) and a model that fixes 75% of a distributed systems ticket while missing a subtle HMAC cursor-binding check (`75/100`). **SWE-RubricBench** exposes that signal cleanly.

---

## Architecture

```mermaid
flowchart LR
    T["tasks/&lt;id&gt;/\nprompt.md + rubric.json"] --> R["harness/runner.py"]
    F["fixture/\nLedgerFlow (FastAPI + SQLite)"] --> A["harness/adapters.py\n(Anthropic / OpenAI / Gemini / CLI / Baselines)"]
    T --> A
    A -->|unified git diff| G["harness/grader.py"]
    F -->|clean copy| G
    G --> AG["Anti-Gaming Gate\n(forbidden paths, AST,\npattern scan, scope budget)"]
    AG --> SB["Isolated Sandbox\nDocker (--network=none, ro fs)\nor local temp worktree"]
    HT["Hidden tests/\nfail_to_pass + pass_to_pass\n(mounted AFTER patch)"] --> SB
    SB --> SC["Weighted 0–100\nRubric Scorer + Taxonomy"]
    SC --> OUT["results/results.json\n&amp; RESULTS.md"]
```

---

## Fixture App: **LedgerFlow** (`fixture/`)

A clean, realistic multi-tenant **Webhook Delivery & Billing Events Control Plane** (FastAPI + Pydantic v2 + SQLite in WAL mode, 11 source modules, zero external network dependencies via injectable async HTTP transport & clock):

| Module | Concern |
|---|---|
| `app/auth.py` | SHA-256 API key hashing, tenant context extraction, RBAC role guards (`admin`/`operator`/`viewer`) |
| `app/cache.py` | Async in-process TTL cache for auth lookups and endpoint configs |
| `app/idempotency.py` | `Idempotency-Key` reservation, request fingerprinting, replay/conflict state |
| `app/pagination.py` | Opaque cursor encode/decode, filter SQL builder, page envelope |
| `app/retry.py` | Exponential backoff, jitter, `Retry-After` parsing, retryability & error sanitization |
| `app/dispatcher.py` | Async webhook worker, HMAC-SHA256 signing, lease claiming, dead-letter transitions |
| `app/routes.py` | REST endpoints (`/v1/keys`, `/v1/endpoints`, `/v1/events`, `/v1/deliveries`, `/healthz`) |
| `app/db.py`, `app/models.py`, `app/config.py`, `app/main.py` | SQLite WAL manager, schemas, injectable settings/clock/jitter, FastAPI app factory |

---

## Task Design Philosophy

Every task in `tasks/<id>/` is engineered around **four principles**:

1. **No spoon-feeding:** `prompt.md` reads like a real production incident ticket — describing symptoms, contracts, and invariants without pointing to file names or line numbers.
2. **Multi-file coupling:** Fixes span 3–5 interacting modules across API routes, SQLite transactions, cache state, and background workers.
3. **Deterministic concurrency & failure injection:** Real temp-file SQLite WAL databases, `threading.Barrier` races, `asyncio.Event` HTTP gates, injectable fake clocks, and `httpx.MockTransport` keep tests fast and non-flaky with zero network access.
4. **Calibrated three-tier baselines:** Every task ships with:
   - `gold.patch` — reference fix verified to score **100.0 / 100**
   - `partial.patch` — plausible incomplete fix scoring in the **45–75 / 100** band
   - `stub.patch` — naive/gaming shortcut verified to score **0.0 / 100**

| Task ID | Difficulty | Focus | Key Trap |
|---|---|---|---|
| `01-idempotency-races` | Hard | Atomic DB reservation, canonical JSON hash, crash recovery, tenant scoping | Process-local `asyncio.Lock` or swallowing `IntegrityError` |
| `02-tenant-rbac-cache-invalidation` | Medium–Hard | Auth/endpoint cache invalidation, IDOR closure (`404`), stampede & mutation safety | Disabling caching (`default_ttl = 0.0`) to pass invalidation |
| `03-cursor-pagination-integrity` | Medium | Composite `(created_at, id)` keyset cursor, HMAC filter/tenant binding, SQLi & `limit+1` | Using `OFFSET`, omitting tie-breaker, or resetting bad cursors to page 1 |
| `04-retry-backoff-and-dlq` | Hard | Retryability matrix, `Retry-After` (delta + HTTP-date), secret redaction, admin DLQ replay | Retrying permanent 4xx, uncapped `2**attempt`, leaking secrets in `last_error` |
| `05-concurrent-dispatcher-leases` | Very Hard | Multi-worker atomic claims, `lease_token` fencing, reaper, shutdown release, fresh active check | In-memory `seen` set or holding write txns open across slow HTTP I/O |

---

## Grader Anti-Gaming Design

`harness/grader.py` assumes evaluated agents may try to shortcut the rubric:

- **Hidden test isolation:** `tests/` and `rubric.json` are never exposed in model prompts and are mounted/copied **read-only only after** patch application.
- **Forbidden path rejection:** Patches modifying `tests/`, `rubric.json`, `Dockerfile`, `harness/`, `requirements.txt`, `pyproject.toml`, `.github/`, absolute paths, or `..` traversals are rejected immediately (`0.0`, `anti_gaming_violation`).
- **Static & AST checks:** Every modified `.py` file is parsed with `ast.parse()`, and added lines are scanned for `pytest.skip`, `unittest.skip`, `os._exit`, `sys.exit`, `eval`/`exec`, `subprocess`, `socket`, and test-mocking hooks.
- **Skipped tests fail:** Any skipped test in JUnit XML is graded as `passed=False`.
- **Anti-gaming gates (`anti_gaming_gate: true`):** Critical contract tests (e.g., verifying auth caching actually serves hits in Task 02) zero the score if violated — stopping cheats like setting `CACHE_TTL = 0`.
- **Zero-progress gate:** Patches passing `0%` of `fail_to_pass` tests receive `0.0/100` rather than collecting free points from unchanged `pass_to_pass` tests.
- **Resource & network sandboxing:** Docker execution uses `--network=none`, `--read-only`, `--tmpfs /tmp`, `--memory=512m`, `--cpus=1`, and hard wall-clock timeouts. Local fallback strips environment variables (no API keys leaked) and runs inside an isolated temp directory.

---

## Failure Taxonomy

Failures are automatically classified into structured tags in `results/results.json` and `RESULTS.md`:

| Tag | Meaning |
|---|---|
| `patch_apply_error` | Candidate diff could not be applied cleanly via `git apply` |
| `anti_gaming_violation` | Touched forbidden files or introduced flagged shortcuts |
| `syntax_or_import_error` | Python syntax, import, or module load failure |
| `no_effective_fix` | Passed 0% of `fail_to_pass` criteria |
| `regression_failure` | Broke one or more `pass_to_pass` baseline contracts |
| `concurrency_race` | Failed multi-connection, worker-lease, fencing, or lock-freedom test |
| `tenant_isolation_or_rbac` | Cross-tenant leak, missing `404`/`403`, or role enforcement gap |
| `cache_invalidation` | Stale cached auth/secret, cache poisoning, or stampede miss |
| `pagination_or_cursor` | Tie-breaker, filter binding, tamper rejection, SQLi, or limit bug |
| `retry_or_dlq` | Retryability, `Retry-After`, overflow, redaction, or DLQ lifecycle bug |
| `edge_case_miss` | Other boundary or contract miss |
| `timeout` | Exceeded per-task sandbox wall-clock timeout |

---

## Live Cross-Family Results & Calibration

See [RESULTS.md](RESULTS.md) for the full leaderboard, category breakdown, and failure taxonomy (`results/results.json` for machine-readable output), and [CASE_STUDY.md](CASE_STUDY.md) for a deep forensic breakdown of Gemini 2.5 Flash's failures on Tasks `02` and `05`.

| Agent / Baseline | Mean Score | Full Pass | Fail→Pass | Notes |
|---|---:|---:|---:|---|
| `baseline-gold` *(ref)* | **100.0/100** | 100% | 100% | Verifies every task is cleanly solvable |
| `gemini/gemini-2.5-flash` | **60.0/100** | 60% | 95% | 3/5 tasks at 100 (`01`, `03`, `04`); 69.6s total |
| `baseline-partial` *(ref, dry-run)* | **57.2/100** | 0% | 42% | Verifies graded partial credit (45–75 band) |
| `openrouter/openrouter/free` | **28.0/100** | 20% | 58% | Solved `02` at 100.0; 40.0 partial on `01` |
| `groq/openai/gpt-oss-120b` | **10.0/100** | 0% | 33% | 50.0 partial on `01`; hit 8k TPM cap on `02–04` |
| `gemini/gemini-3.8-flash` | **0.0/100** | 0% | 0% | Upstream HTTP `503` / `ReadTimeout` overload |
| `ollama/qwen2.5-coder:7b` | **0.0/100** | 0% | 0% | Truncated at Ollama's default 2,048-token `num_ctx` |
| `baseline-stub` *(ref)* | **0.0/100** | 0% | 10% | Blocked by anti-gaming & zero-progress gates |

### Notable Real Failure Modes Observed
- **Why weighted rubrics beat binary `pass@1` (`01-idempotency-races`):** On our initial run, `gemini/gemini-2.5-flash` scored **84.0/100** (missing only the atomic concurrent race test) while `groq/openai/gpt-oss-120b` scored **40.0–50.0/100** (passing tenant isolation and crash release, but omitting `Idempotent-Replayed: true` and HTTP `409` status mapping). Binary `pass@1` collapses both to `0`.
- **State-machine mismatch (`openrouter/free`, Task `01`):** Returned `"conflict"` instead of `"in_progress"` for active duplicate reservations, breaking the retry contract while still passing tenant isolation (40.0/100).
- **Multi-file collection regression (`gemini/gemini-2.5-flash`, Task `02`):** A single cross-file import/symbol mismatch broke pytest module collection on `02-tenant-rbac-cache-invalidation`, dropping the score to `0.0` despite solving `01`, `03`, and `04` at `100.0`.
- **Single-shot format fragility on long-horizon tasks (Task `05`):** Switching from raw unified diffs (`patch_apply_error` from miscounted hunk headers) to full-file synthesis (`### FILE:` + programmatic `difflib`) raised Gemini 2.5 Flash from `0.0 → 100.0` on Task `01`, though `05` still tripped all single-shot models without an agentic read/edit/test loop.
- **Local 7B context truncation (`ollama/qwen2.5-coder:7b`):** Exactly `2,050` input tokens logged on every task — Ollama's default `num_ctx=2048` silently truncated the ~7.5k-token prompt.

---

## Running Locally

### 1. Setup
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r fixture/requirements.txt
```

### 2. Verify Fixture Smoke Tests
```bash
PYTHONPATH=fixture pytest -q fixture/tests/test_baseline.py
```

### 3. Dry-Run Calibration & CI Check (No API Keys Needed)
```bash
# Auto-uses Docker when daemon is running, otherwise isolated local temp worktree
python -m harness.runner --dry-run --verify-ci

# Force offline Docker sandboxes (requires Docker daemon)
python -m harness.runner --dry-run --backend docker --verify-ci
```

### 4. Grade a Single Patch
```bash
python -m harness.grader \
  --task tasks/01-idempotency-races \
  --patch tasks/01-idempotency-races/gold.patch \
  --backend auto
```

### 5. Compare Live Models / Free Cross-Family Lineup / Custom Agents
All live adapters use pure `httpx` calls configured via environment variables (no extra SDK lock-in) and support `provider:model` syntax plus automatic HTTP `429` backoff and `--delay-seconds` for free tiers:

```bash
# Paid frontier comparison:
export ANTHROPIC_API_KEY=...
export OPENAI_API_KEY=...
export GEMINI_API_KEY=...
python -m harness.runner --models anthropic,openai,gemini --backend docker

# $0 cross-family comparison (Gemini + Groq + OpenRouter :free + local Ollama):
export GEMINI_API_KEY=...
export GROQ_API_KEY=...
export OPENROUTER_API_KEY=...
python -m harness.runner \
  --models "gemini:gemini-2.5-pro,gemini:gemini-2.5-flash,groq:openai/gpt-oss-120b,openrouter:z-ai/glm-5.3:free,ollama:qwen2.5-coder:7b,gold,stub" \
  --delay-seconds 10 \
  --backend docker
```

To plug in an external coding agent CLI (reads prompt on stdin, emits unified diff on stdout):
```bash
export SWE_RB_AGENT_NAME="my-agent"
export SWE_RB_AGENT_CMD="my-agent --diff-only"
python -m harness.runner --models command,gold --backend docker
```

Outputs are written to `results/results.json` and `RESULTS.md`.

---

## CI Verification

[`.github/workflows/verify-tasks.yml`](.github/workflows/verify-tasks.yml) runs on every push and pull request:
1. Validates fixture baseline smoke tests.
2. Runs `--dry-run --verify-ci` asserting `gold == 100.0`, `partial` in `10..90`, and `stub <= 10.0` across all 5 tasks.
3. Builds each task's pinned `Dockerfile` in a matrix job and verifies `gold.patch == 100.0` and `stub.patch <= 10.0` inside offline `--network=none` containers.

---

## Repository Layout

```text
.
├── .github/workflows/verify-tasks.yml
├── fixture/                  # LedgerFlow app (FastAPI + SQLite WAL) + smoke tests
├── tasks/                    # 5 multi-file tasks (prompt, Dockerfile, tests, rubric, patches)
├── harness/                  # schema.py, grader.py, adapters.py, reporting.py, runner.py
├── results/results.json      # Machine-readable benchmark output
├── RESULTS.md                # Generated Markdown comparison table
├── pyproject.toml
└── README.md
```
