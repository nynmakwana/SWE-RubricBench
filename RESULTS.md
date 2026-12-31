# SWE-RubricBench Results

- **Generated:** `2026-12-31T01:48:34Z`
- **Execution backend:** `local`
- **Tasks evaluated:** `5`
- **Mode:** `mixed`

## Leaderboard

| Rank | Agent / Baseline | Mean Score | Full Pass Rate | Fail→Pass | Pass→Pass | Latency (s) | Tokens (in/out) | Est. Cost |
|---:|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | `baseline-gold` *(baseline)* | **100.0/100** | 100% | 100% | 100% | — | — | — |
| 2 | `gemini/gemini-2.5-flash` | **60.0/100** | 60% | 95% | 90% | 69.62 | 42,138/25,341 | $0.0000 |
| 3 | `openrouter/openrouter/free` | **28.0/100** | 20% | 58% | 100% | 687.92 | 36,434/49,262 | $0.0000 |
| 4 | `groq/openai/gpt-oss-120b` | **10.0/100** | 0% | 33% | 100% | 26.73 | 13,737/6,144 | $0.0000 |
| 5 | `gemini/gemini-3.8-flash` | **0.0/100** | 0% | 0% | 0% | 584.45 | 0/0 | $0.0000 |
| 6 | `ollama/qwen2.5-coder:7b` | **0.0/100** | 0% | 0% | 0% | 486.47 | 10,250/7,897 | $0.0000 |
| 7 | `baseline-stub` *(baseline)* | **0.0/100** | 0% | 10% | 93% | — | — | — |

## Per-Task Rubric Scores (0–100)

| Task | `baseline-gold` | `gemini/gemini-2.5-flash` | `openrouter/openrouter/free` | `groq/openai/gpt-oss-120b` | `gemini/gemini-3.8-flash` | `ollama/qwen2.5-coder:7b` | `baseline-stub` |
|---|---:|---:|---:|---:|---:|---:|---:|
| `01-idempotency-races` | 100.0 ✅ | 100.0 ✅ | 40.0 | 50.0 | 0.0 | 0.0 | 0.0 |
| `02-tenant-rbac-cache-invalidation` | 100.0 ✅ | 0.0 | 100.0 ✅ | 0.0 | 0.0 | 0.0 | 0.0 |
| `03-cursor-pagination-integrity` | 100.0 ✅ | 100.0 ✅ | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| `04-retry-backoff-and-dlq` | 100.0 ✅ | 100.0 ✅ | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |
| `05-concurrent-dispatcher-leases` | 100.0 ✅ | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 | 0.0 |

## Rubric Category Averages

| Category | `baseline-gold` | `gemini/gemini-2.5-flash` | `openrouter/openrouter/free` | `groq/openai/gpt-oss-120b` | `gemini/gemini-3.8-flash` | `ollama/qwen2.5-coder:7b` | `baseline-stub` |
|---|---:|---:|---:|---:|---:|---:|---:|
| Correctness (Fail-to-Pass) | 40.0/40 | 30.0/40 | 20.0/40 | 0.0/40 | — | 0.0/40 | 8.0/40 |
| Regressions (Pass-to-Pass) | 15.0/15 | 11.2/15 | 15.0/15 | 15.0/15 | — | 0.0/15 | 13.6/15 |
| Edge Cases & Crash Recovery | 17.0/17 | 12.5/16 | 7.5/18 | 10.0/20 | — | 0.0/20 | 0.0/17 |
| Security & Tenant Isolation | 18.0/18 | 13.8/19 | 17.5/18 | 15.0/15 | — | 0.0/15 | 0.0/18 |
| Code Quality & Diff Cleanliness | 10.0/10 | 10.0/10 | 10.0/10 | 10.0/10 | — | 10.0/10 | 10.0/10 |

## Failure Taxonomy

| Tag | Occurrences |
|---|---:|
| `patch_apply_error` | 9 |
| `adapter_error` | 8 |
| `edge_case_miss` | 7 |
| `no_effective_fix` | 6 |
| `concurrency_race` | 6 |
| `regression_failure` | 3 |
| `tenant_isolation_or_rbac` | 3 |
| `cache_invalidation` | 1 |
| `pagination_or_cursor` | 1 |
| `retry_or_dlq` | 1 |
