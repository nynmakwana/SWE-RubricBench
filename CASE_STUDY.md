# Failure Analysis Case Study: Separating Model Weaknesses from Eval Harness Bugs

When `gemini/gemini-2.5-flash` scored **100.0/100** on Tasks `01`, `03`, and `04` yet **0.0/100** on Tasks `02` and `05` in our initial live run (`RESULTS.md`), a naive leaderboard would simply mark both as model failures. Archiving raw responses and patches (`--save-artifacts results/case_study`) and preserving full JUnit tracebacks revealed two **much more interesting root causes**.

---

## Case 1: `02-tenant-rbac-cache-invalidation` — Inline Self-Correction Broke Patch Synthesis

- **Observed score:** `0.0/100` (`patch_apply_error`: `error: patch failed: app/cache.py:1`)
- **What the model actually produced:**
  - Gemini implemented defensive deep-copying, singleflight coalescing via `asyncio.Future`, and cache invalidation across the right files (`app/cache.py`, `app/auth.py`, `app/routes.py`).
  - Mid-generation inside `app/cache.py`, it made a typo (`fn stats(self) -> dict[str, int]: # wait, syntax typo in my thoughts, let's write valid python:`), closed the fenced block, and **re-emitted a second, corrected `### FILE: app/cache.py` block**.
- **Root cause (harness bug, not model reasoning):**
  - Our initial `response_to_patch()` converted every `### FILE:` block in order without deduplicating by file path, concatenating **both** the buggy first diff and the corrected second diff into one patch — causing `git apply` to reject `app/cache.py`.
- **Fix landed & re-graded (`patch_applied: True`):**
  - Updated `response_to_patch()` in [`harness/adapters.py`](harness/adapters.py) to use **last-write-wins deduplication** per normalized file path.
  - Re-grading the exact archived response revealed the **true underlying root cause**: `ImportError: cannot import name 'create_tenant' from 'app.auth'`. Under `--compact-prompt` (28 KB cap), `app/auth.py` was **not** included in the retrieved context (`cache.py`, `config.py`, `dispatcher.py`, `routes.py`), so Gemini **rewrote `app/auth.py` from memory** and accidentally deleted `create_tenant`!

---

## Case 2: `05-concurrent-dispatcher-leases` — Context Retrieval Omitted a File, Triggering Hallucinated Rewrite

- **Observed score:** `0.0/100` (`no_effective_fix`, `edge_case_miss`; `pass_to_pass` = **3/3 passed (15/15)**)
- **What the model actually produced:**
  - In `app/dispatcher.py`, Gemini correctly implemented **almost all** the hard concurrency requirements:
    - `reap_expired_leases()` inside `BEGIN IMMEDIATE`
    - `release_unstarted()` fenced by `AND lease_token = ? AND status = 'delivering'`
    - Atomic claiming with `lease_expires_at`
    - `asyncio.CancelledError` lease release in `run_once()`
  - However, under `--compact-prompt` (28 KB cap designed for Groq's 8k TPM free tier), Task 05's lexical retriever selected 8 smaller modules (`auth.py`, `cache.py`, `config.py`, `db.py`, `dispatcher.py`, `idempotency.py`, `main.py`, `retry.py`) and **omitted `app/routes.py`** (15.8 KB).
  - Instead of leaving `app/routes.py` untouched, Gemini **rewrote `app/routes.py` from memory** (shrinking it from 434 lines to 242 lines and producing an 860-line total diff!), introducing a FastAPI route definition error at `@router.delete("/endpoints/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)` that broke `test_fail_to_pass.py` module collection.
  - Because `test_pass_to_pass.py` tests `Dispatcher` directly without importing `app.main`, all 3 regression tests passed while `test_fail_to_pass.py` failed to collect — triggering the zero-progress gate (`0.0/100`).
- **Two lessons for eval design:**
  1. **Always evaluate comparable models with full context** (avoiding truncation or aggressive file omission that penalizes models unpredictably).
  2. **Model discipline matters too:** even when a file is omitted from context, a strong software engineering agent should **not** overwrite unseen files from memory — it should only modify files it has read.

---

## Takeaways for Benchmark Engineering
1. **Archive raw model outputs & full tracebacks from day one:** without `--save-artifacts` and full JUnit `error.text`, both failures above looked opaque (`"collection failure"` and `"Empty patch"`).
2. **Audit `0.0` scores manually:** in research SWE evals, a surprising fraction of apparent zeros come from parser assumptions, context-budget truncation, or brittle output formatting rather than true algorithmic failure.
3. **Never ship truncated comparisons without flagging them:** keeping full-context runs separate from compact/free-tier runs (e.g., serving open-weight models via vLLM with identical `temperature=0`, `max_tokens`, and context window) prevents confounding infrastructure limits with model capability.
