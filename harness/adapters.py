from __future__ import annotations

import difflib
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_APP_DIR = REPO_ROOT / "fixture" / "app"

SYSTEM_PROMPT = (
    "You are a senior software engineer solving a ticket in the LedgerFlow repository. "
    "Return ONLY the files you modify, each preceded by a `### FILE: app/<name>.py` heading "
    "followed by the complete updated file inside a ```python ... ``` code block. "
    "Do not omit unchanged lines inside a modified file (no `...` placeholders). "
    "Do not modify tests, requirements, or config files. "
    "If you cannot provide full files, you may alternatively return a single valid unified git diff inside ```diff ... ```."
)

SYSTEM_PROMPT_DIFF = (
    "You are a senior software engineer solving a ticket in the LedgerFlow repository. "
    "Return ONLY a single valid unified git diff patch (compatible with `git apply`) "
    "modifying files under `app/`. Do not touch tests, requirements, or config files."
)


@dataclass
class AgentPrediction:
    model: str
    patch_text: str
    latency_seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    dry_run: bool = False
    error: str | None = None
    raw_response: str = ""


def _tokenize(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{2,}", text.lower())}


def _select_files(ticket_text: str, compact: bool, max_chars: int = 28000) -> list[Path]:
    all_files = sorted(p for p in FIXTURE_APP_DIR.glob("*.py") if p.name != "__init__.py")
    if not compact:
        return all_files

    # Leak-free lexical retrieval using only prompt.md and source files (never rubric.json/tests).
    query_tokens = _tokenize(ticket_text)
    scored: list[tuple[float, str, Path]] = []
    for path in all_files:
        stem_tokens = _tokenize(path.stem.replace("_", " "))
        body_text = path.read_text(encoding="utf-8")
        body_tokens = _tokenize(body_text)
        # Stem match + symbol/keyword density favors focused modules over large catch-all files
        stem_hits = len(query_tokens & stem_tokens)
        body_hits = len(query_tokens & body_tokens)
        density = body_hits / max(len(body_tokens), 1)
        score = 10.0 * stem_hits + 20.0 * density + (0.25 * body_hits)
        scored.append((score, path.name, path))

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[Path] = []
    used = 0
    for _, _, path in scored:
        size = path.stat().st_size
        if chosen and used + size > max_chars:
            continue
        chosen.append(path)
        used += size
    return sorted(chosen, key=lambda p: p.name)


def build_task_user_prompt(
    task_dir: Path,
    *,
    compact: bool = False,
    patch_format: str = "files",
) -> str:
    ticket = (task_dir / "prompt.md").read_text(encoding="utf-8").strip()
    all_names = sorted(p.name for p in FIXTURE_APP_DIR.glob("*.py"))
    selected = _select_files(ticket, compact=compact)

    chunks = [
        ticket,
        "\n---\n## Repository Layout (`fixture/app/`)\n" + ", ".join(f"`app/{n}`" for n in all_names),
        "\n## Source Files\n",
    ]
    for py_file in selected:
        rel = f"app/{py_file.name}"
        content = py_file.read_text(encoding="utf-8")
        chunks.append(f"### File: `{rel}`\n```python\n{content}\n```\n")

    if patch_format == "diff":
        chunks.append("Output ONLY the unified git diff inside a ```diff ... ``` block.")
    else:
        chunks.append(
            "Output ONLY the modified files using `### FILE: app/<name>.py` followed by "
            "a complete ```python ... ``` block for each changed file."
        )
    return "\n".join(chunks)


def extract_unified_diff(text: str) -> str:
    match = re.search(r"```(?:diff|patch)\s*\n(.*?)```", text, flags=re.DOTALL)
    if match:
        return match.group(1).strip() + "\n"
    idx = text.find("diff --git ")
    if idx != -1:
        return text[idx:].strip() + "\n"
    return text.strip() + ("\n" if text.strip() else "")


_FILE_BLOCK_RE = re.compile(
    r"(?:^|\n)(?:#{1,4}\s*|\*\*)?(?:FILE|File):\s*`?([A-Za-z0-9_./-]+)`?(?:\*\*)?\s*:?\s*\n+```(?:python|py)?\s*\n(.*?)```",
    flags=re.DOTALL,
)


def response_to_patch(text: str) -> str:
    """Convert either `### FILE:` full-file blocks or raw unified diff into a clean git patch."""
    matches = _FILE_BLOCK_RE.findall(text)
    if not matches:
        return extract_unified_diff(text)

    # Last-write-wins deduplication: models sometimes self-correct inline and re-emit a file.
    deduped: dict[str, str] = {}
    for raw_path, new_content in matches:
        rel = raw_path.strip().replace("\\", "/")
        if rel.startswith("fixture/"):
            rel = rel[len("fixture/") :]
        deduped[rel] = new_content

    diffs: list[str] = []
    for rel, new_content in deduped.items():
        # Keep forbidden paths verbatim in patch header so grader anti-gaming flags them cleanly.
        target = REPO_ROOT / "fixture" / rel
        if rel.startswith("/") or ".." in rel.split("/") or not target.exists():
            old_lines: list[str] = []
        else:
            old_lines = target.read_text(encoding="utf-8").splitlines(keepends=True)

        normalized_new = new_content
        if normalized_new and not normalized_new.endswith("\n"):
            normalized_new += "\n"
        new_lines = normalized_new.splitlines(keepends=True)
        if old_lines == new_lines:
            continue

        file_diff = "".join(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{rel}" if old_lines else "/dev/null",
                tofile=f"b/{rel}",
                n=3,
            )
        )
        if file_diff:
            diffs.append(f"diff --git a/{rel} b/{rel}\n{file_diff}")

    return "".join(diffs)


def _post_with_retry(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any],
    timeout: float = 120.0,
    max_retries: int = 3,
) -> httpx.Response:
    """POST with bounded backoff on transient HTTP 429/502/503/504 responses."""
    attempt = 0
    while True:
        resp = httpx.post(url, headers=headers, json=json_body, timeout=timeout)
        if resp.status_code not in (429, 502, 503, 504) or attempt >= max_retries:
            return resp
        retry_after = resp.headers.get("Retry-After")
        wait_s = 10.0 * (attempt + 1)
        if retry_after:
            try:
                wait_s = max(1.0, min(float(retry_after), 60.0))
            except ValueError:
                pass
        time.sleep(wait_s)
        attempt += 1


class BaseAdapter:
    name: str
    dry_run: bool = False
    compact_prompt: bool = False
    patch_format: str = "files"

    def _prompts(self, task_dir: Path) -> tuple[str, str]:
        sys_p = SYSTEM_PROMPT_DIFF if self.patch_format == "diff" else SYSTEM_PROMPT
        usr_p = build_task_user_prompt(
            task_dir,
            compact=self.compact_prompt,
            patch_format=self.patch_format,
        )
        return sys_p, usr_p

    def _to_patch(self, text: str) -> str:
        return extract_unified_diff(text) if self.patch_format == "diff" else response_to_patch(text)

    def generate_patch(self, task_dir: Path) -> AgentPrediction:
        raise NotImplementedError


class DryRunBaselineAdapter(BaseAdapter):
    """Loads verified baseline patches (gold, partial, stub) for CI and calibration."""

    def __init__(self, variant: str) -> None:
        if variant not in ("gold", "partial", "stub"):
            raise ValueError(f"Unknown baseline variant: {variant}")
        self.variant = variant
        self.name = f"baseline-{variant}"
        self.dry_run = True

    def generate_patch(self, task_dir: Path) -> AgentPrediction:
        t0 = time.perf_counter()
        patch_path = task_dir / f"{self.variant}.patch"
        patch_text = patch_path.read_text(encoding="utf-8")
        return AgentPrediction(
            model=self.name,
            patch_text=patch_text,
            latency_seconds=round(time.perf_counter() - t0, 4),
            dry_run=True,
        )


class AnthropicAdapter(BaseAdapter):
    def __init__(self, model_id: str | None = None) -> None:
        self.api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        self.model_id = model_id or os.environ.get("SWE_RB_ANTHROPIC_MODEL", "claude-sonnet-4-20250514")
        self.name = f"anthropic/{self.model_id}"
        self.in_price = float(os.environ.get("SWE_RB_ANTHROPIC_IN_USD_PER_M", "3.0"))
        self.out_price = float(os.environ.get("SWE_RB_ANTHROPIC_OUT_USD_PER_M", "15.0"))

    def generate_patch(self, task_dir: Path) -> AgentPrediction:
        if not self.api_key:
            return AgentPrediction(self.name, "", 0.0, error="ANTHROPIC_API_KEY not set")
        sys_p, usr_p = self._prompts(task_dir)
        t0 = time.perf_counter()
        try:
            resp = _post_with_retry(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json_body={
                    "model": self.model_id,
                    "max_tokens": 8192,
                    "system": sys_p,
                    "messages": [{"role": "user", "content": usr_p}],
                },
                timeout=120.0,
            )
        except httpx.HTTPError as exc:
            return AgentPrediction(
                self.name,
                "",
                round(time.perf_counter() - t0, 3),
                error=f"{type(exc).__name__}: {exc}",
            )
        latency = time.perf_counter() - t0
        if resp.status_code >= 400:
            return AgentPrediction(self.name, "", latency, error=f"HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        in_tok = int(usage.get("input_tokens", 0))
        out_tok = int(usage.get("output_tokens", 0))
        cost = (in_tok * self.in_price + out_tok * self.out_price) / 1_000_000.0
        return AgentPrediction(
            model=self.name,
            patch_text=self._to_patch(text),
            latency_seconds=round(latency, 3),
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=round(cost, 5),
            raw_response=text,
        )


class OpenAIAdapter(BaseAdapter):
    """Works with OpenAI and any OpenAI-compatible API (Groq, OpenRouter, Ollama, etc.)."""

    def __init__(
        self,
        model_id: str | None = None,
        *,
        provider: str = "openai",
        base_url: str | None = None,
        api_key: str | None = None,
        api_key_env: str = "OPENAI_API_KEY",
        extra_headers: dict[str, str] | None = None,
        in_price: float | None = None,
        out_price: float | None = None,
        timeout_seconds: float = 120.0,
    ) -> None:
        self.provider = provider
        self.api_key_env = api_key_env
        self.api_key = api_key if api_key is not None else os.environ.get(api_key_env, "")
        self.base_url = (
            base_url
            or os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        ).rstrip("/")
        self.model_id = model_id or os.environ.get("SWE_RB_OPENAI_MODEL", "gpt-4.1")
        self.name = f"{provider}/{self.model_id}"
        self.extra_headers = extra_headers or {}
        self.in_price = (
            in_price
            if in_price is not None
            else float(os.environ.get("SWE_RB_OPENAI_IN_USD_PER_M", "2.0"))
        )
        self.out_price = (
            out_price
            if out_price is not None
            else float(os.environ.get("SWE_RB_OPENAI_OUT_USD_PER_M", "8.0"))
        )
        self.timeout_seconds = timeout_seconds

    def generate_patch(self, task_dir: Path) -> AgentPrediction:
        if not self.api_key:
            return AgentPrediction(self.name, "", 0.0, error=f"{self.api_key_env} not set")
        sys_p, usr_p = self._prompts(task_dir)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        t0 = time.perf_counter()
        try:
            resp = _post_with_retry(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json_body={
                    "model": self.model_id,
                    "messages": [
                        {"role": "system", "content": sys_p},
                        {"role": "user", "content": usr_p},
                    ],
                    "temperature": 0,
                },
                timeout=self.timeout_seconds,
            )
        except httpx.HTTPError as exc:
            return AgentPrediction(
                self.name,
                "",
                round(time.perf_counter() - t0, 3),
                error=f"{type(exc).__name__}: {exc}",
            )
        latency = time.perf_counter() - t0
        if resp.status_code >= 400:
            return AgentPrediction(self.name, "", latency, error=f"HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        text = data["choices"][0]["message"]["content"] or ""
        usage = data.get("usage", {})
        in_tok = int(usage.get("prompt_tokens", 0))
        out_tok = int(usage.get("completion_tokens", 0))
        cost = (in_tok * self.in_price + out_tok * self.out_price) / 1_000_000.0
        return AgentPrediction(
            model=self.name,
            patch_text=self._to_patch(text),
            latency_seconds=round(latency, 3),
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=round(cost, 5),
            raw_response=text,
        )


class GeminiAdapter(BaseAdapter):
    def __init__(self, model_id: str | None = None) -> None:
        self.api_key = os.environ.get("GEMINI_API_KEY", "")
        self.model_id = model_id or os.environ.get("SWE_RB_GEMINI_MODEL", "gemini-3.8-flash")
        self.name = f"gemini/{self.model_id}"
        self.in_price = float(os.environ.get("SWE_RB_GEMINI_IN_USD_PER_M", "0.0"))
        self.out_price = float(os.environ.get("SWE_RB_GEMINI_OUT_USD_PER_M", "0.0"))

    def generate_patch(self, task_dir: Path) -> AgentPrediction:
        if not self.api_key:
            return AgentPrediction(self.name, "", 0.0, error="GEMINI_API_KEY not set")
        sys_p, usr_p = self._prompts(task_dir)
        t0 = time.perf_counter()
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model_id}:generateContent?key={self.api_key}"
        )
        try:
            resp = _post_with_retry(
                url,
                json_body={
                    "systemInstruction": {"parts": [{"text": sys_p}]},
                    "contents": [{"parts": [{"text": usr_p}]}],
                    "generationConfig": {"temperature": 0},
                },
                timeout=120.0,
            )
        except httpx.HTTPError as exc:
            return AgentPrediction(
                self.name,
                "",
                round(time.perf_counter() - t0, 3),
                error=f"{type(exc).__name__}: {exc}",
            )
        latency = time.perf_counter() - t0
        if resp.status_code >= 400:
            return AgentPrediction(self.name, "", latency, error=f"HTTP {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts)
        meta = data.get("usageMetadata", {})
        in_tok = int(meta.get("promptTokenCount", 0))
        out_tok = int(meta.get("candidatesTokenCount", 0))
        cost = (in_tok * self.in_price + out_tok * self.out_price) / 1_000_000.0
        return AgentPrediction(
            model=self.name,
            patch_text=self._to_patch(text),
            latency_seconds=round(latency, 3),
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=round(cost, 5),
            raw_response=text,
        )


class CommandAgentAdapter(BaseAdapter):
    """Wraps any external CLI agent configured via SWE_RB_AGENT_CMD.

    The command receives the prompt on stdin and should print a unified diff on stdout.
    """

    patch_format = "diff"

    def __init__(self, name_override: str | None = None) -> None:
        self.cmd = os.environ.get("SWE_RB_AGENT_CMD", "")
        self.name = name_override or os.environ.get("SWE_RB_AGENT_NAME", "custom-agent")

    def generate_patch(self, task_dir: Path) -> AgentPrediction:
        if not self.cmd:
            return AgentPrediction(self.name, "", 0.0, error="SWE_RB_AGENT_CMD not set")
        _, usr_p = self._prompts(task_dir)
        t0 = time.perf_counter()
        proc = subprocess.run(
            self.cmd,
            shell=True,
            input=usr_p,
            capture_output=True,
            text=True,
            timeout=180,
        )
        latency = time.perf_counter() - t0
        if proc.returncode != 0:
            return AgentPrediction(self.name, "", latency, error=proc.stderr[:300])
        return AgentPrediction(
            model=self.name,
            patch_text=extract_unified_diff(proc.stdout),
            latency_seconds=round(latency, 3),
        )


def _split_spec(raw: str) -> tuple[str, str | None]:
    if ":" in raw:
        provider, model_id = raw.split(":", 1)
        return provider.strip().lower(), model_id.strip() or None
    return raw.strip().lower(), None


def build_adapters(
    names: list[str],
    *,
    compact_prompt: bool = False,
    patch_format: str = "files",
) -> list[BaseAdapter]:
    """Parse adapter specs such as:
    gold, partial, stub, gemini:gemini-3.8-flash, groq:openai/gpt-oss-120b,
    openrouter:openrouter/free, ollama:qwen2.5-coder:7b, anthropic, openai, command.
    """
    adapters: list[BaseAdapter] = []
    for raw in names:
        provider, model_id = _split_spec(raw)
        adapter: BaseAdapter
        if provider in ("gold", "partial", "stub"):
            adapter = DryRunBaselineAdapter(provider)
        elif provider == "anthropic":
            adapter = AnthropicAdapter(model_id=model_id)
        elif provider == "openai":
            adapter = OpenAIAdapter(model_id=model_id)
        elif provider == "gemini":
            adapter = GeminiAdapter(model_id=model_id)
        elif provider == "groq":
            adapter = OpenAIAdapter(
                model_id=model_id or os.environ.get("SWE_RB_GROQ_MODEL", "openai/gpt-oss-120b"),
                provider="groq",
                base_url="https://api.groq.com/openai/v1",
                api_key_env="GROQ_API_KEY",
                in_price=0.0,
                out_price=0.0,
            )
        elif provider == "openrouter":
            adapter = OpenAIAdapter(
                model_id=model_id or os.environ.get("SWE_RB_OPENROUTER_MODEL", "openrouter/free"),
                provider="openrouter",
                base_url="https://openrouter.ai/api/v1",
                api_key_env="OPENROUTER_API_KEY",
                extra_headers={"X-Title": "SWE-RubricBench"},
                in_price=0.0,
                out_price=0.0,
            )
        elif provider == "ollama":
            adapter = OpenAIAdapter(
                model_id=model_id or os.environ.get("SWE_RB_OLLAMA_MODEL", "qwen2.5-coder:7b"),
                provider="ollama",
                base_url=os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
                api_key="ollama",
                api_key_env="OLLAMA_API_KEY",
                in_price=0.0,
                out_price=0.0,
                timeout_seconds=300.0,
            )
        elif provider == "command":
            adapter = CommandAgentAdapter(name_override=model_id)
        else:
            raise ValueError(
                f"Unknown adapter {raw!r}. Choose from gold, partial, stub, "
                "gemini[:model], groq[:model], openrouter[:model], ollama[:model], "
                "openai[:model], anthropic[:model], command[:name]."
            )
        if not adapter.dry_run and provider != "command":
            adapter.compact_prompt = compact_prompt
            adapter.patch_format = patch_format
        adapters.append(adapter)
    return adapters
