"""Model backends for the jobs Haiku and Sonnet do in Geller (Claude has no embeddings endpoint).

  cli      headless Claude Code (`claude -p`), billed to the user's Claude Max/Pro subscription
  api      Anthropic Python SDK (API key, auth token or `ant auth` profile); Batches for bulk work
  packets  no direct calls: work is exported as JSONL for the calling Claude Code session
  none     no model calls
"""

from __future__ import annotations

import atexit
import glob
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass

from .config import Config
from .store import Store

MODEL_ALIASES = {"cheap": "cheap", "haiku": "cheap", "strong": "strong", "sonnet": "strong"}


class LLMError(RuntimeError):
    pass


class NoBackend(LLMError):
    pass


class CallCapReached(LLMError):
    pass


@dataclass
class Reply:
    text: str
    tokens_in: int
    tokens_out: int


def find_claude(explicit: str = "") -> str | None:
    """The `claude` binary: config, PATH, the Claude Code native install, then a VS Code bundle."""
    if explicit:
        return explicit if pathlib.Path(explicit).exists() else None
    p = shutil.which("claude")
    if p:
        return p
    home = pathlib.Path.home()
    for cand in (home / ".claude" / "local" / "claude", home / ".local" / "bin" / "claude"):
        if cand.exists():
            return str(cand)
    bundles = sorted(glob.glob(
        str(home) + "/.vscode*/extensions/anthropic.claude-code-*/resources/native-binary/claude"
    ), key=_bundle_version)
    return bundles[-1] if bundles else None


def _bundle_version(path: str) -> tuple[int, ...]:
    """(2, 1, 296) for .../anthropic.claude-code-2.1.296-linux-x64/...; a string sort would rank
    2.1.99 above 2.1.100."""
    m = re.search(r"anthropic\.claude-code-(\d+(?:\.\d+)*)", path)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


class CliBackend:
    name = "cli"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.binary = find_claude(cfg["models"].get("cli_path", ""))
        if not self.binary:
            raise NoBackend("claude CLI not found (set models.cli_path or install Claude Code)")
        self._workdir: str | None = None
        self._workdir_lock = threading.Lock()

    @property
    def workdir(self) -> str:
        """An empty working directory (no project CLAUDE.md, nothing for tools to touch), made on
        the first call and removed at exit; `geller status` and other commands that only build a
        backend leave nothing behind."""
        with self._workdir_lock:
            if self._workdir is None:
                self._workdir = tempfile.mkdtemp(prefix="geller-llm-")
                atexit.register(shutil.rmtree, self._workdir, True)
            return self._workdir

    def complete(self, system: str, user: str, model: str, max_tokens: int) -> Reply:
        cmd = [
            self.binary, "-p",
            "--model", model,
            "--output-format", "json",
            "--tools", "",
            "--system-prompt", system,
            "--max-turns", "1",
            "--no-session-persistence",
            "--strict-mcp-config",
            # Claude Code turns extended thinking on by default; for extraction and summarizing
            # it multiplied output tokens ~10x (measured 2026-10-08) without improving results.
            "--settings", '{"alwaysThinkingEnabled": false}',
        ]
        env = {**os.environ, "MAX_THINKING_TOKENS": "0"}
        try:
            r = subprocess.run(
                cmd, input=user, capture_output=True, text=True,
                timeout=int(self.cfg["models"]["timeout_s"]), cwd=self.workdir, env=env,
            )
        except subprocess.TimeoutExpired as e:
            raise LLMError(f"claude CLI timed out after {e.timeout}s") from e
        if r.returncode != 0 and not r.stdout.strip():
            raise LLMError(f"claude CLI failed ({r.returncode}): {r.stderr.strip()[:300]}")
        try:
            data = json.loads(r.stdout)
        except json.JSONDecodeError as e:
            raise LLMError(f"claude CLI returned non-JSON output: {r.stdout[:200]}") from e
        if data.get("is_error"):
            raise LLMError(f"claude CLI error: {str(data.get('result') or data)[:300]}")
        u = data.get("usage") or {}
        tin = int(u.get("input_tokens", 0)) + int(u.get("cache_creation_input_tokens", 0)) \
            + int(u.get("cache_read_input_tokens", 0))
        return Reply(text=data.get("result") or "", tokens_in=tin, tokens_out=int(u.get("output_tokens", 0)))


class ApiBackend:
    name = "api"

    def __init__(self, cfg: Config):
        try:
            import anthropic
        except ImportError as e:
            raise NoBackend("the api backend needs the SDK: pip install 'geller[api]'") from e
        self.anthropic = anthropic
        # Zero-arg client: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or an `ant auth login` profile.
        self.client = anthropic.Anthropic()

    @staticmethod
    def request_params(system: str, user: str, model: str, max_tokens: int) -> dict:
        params: dict = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        # Haiku 4.5 rejects `effort`; current Sonnet/Opus default to high effort, which is more
        # thinking than retrieval-grounded summarizing needs.
        if not model.startswith("claude-haiku"):
            params["output_config"] = {"effort": "low"}
        return params

    def complete(self, system: str, user: str, model: str, max_tokens: int) -> Reply:
        a = self.anthropic
        try:
            resp = self.client.messages.create(**self.request_params(system, user, model, max_tokens))
        except a.NotFoundError as e:
            raise LLMError(f"model not found: {model}") from e
        except a.RateLimitError as e:
            raise LLMError("rate limited by the Anthropic API (the SDK already retried)") from e
        except a.APIStatusError as e:
            raise LLMError(f"Anthropic API error {e.status_code}: {e.message}") from e
        except a.APIConnectionError as e:
            raise LLMError(f"could not reach the Anthropic API: {e}") from e
        if resp.stop_reason == "refusal":
            raise LLMError("the model declined this request")
        text = "".join(b.text for b in resp.content if b.type == "text")
        return Reply(text=text, tokens_in=resp.usage.input_tokens, tokens_out=resp.usage.output_tokens)


def make_backend(cfg: Config, override: str | None = None):
    choice = (override or cfg["models"]["backend"] or "auto").lower()
    if choice == "none":
        return None
    if choice == "packets":
        return "packets"
    if choice == "cli":
        return CliBackend(cfg)
    if choice == "api":
        return ApiBackend(cfg)
    # auto
    if find_claude(cfg["models"].get("cli_path", "")):
        return CliBackend(cfg)
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return ApiBackend(cfg)
    return None


class LLM:
    """Backend + model aliases + per-run call cap + usage accounting."""

    def __init__(self, cfg: Config, store: Store, backend_override: str | None = None):
        self.cfg = cfg
        self.store = store
        self.backend = make_backend(cfg, backend_override)
        self.calls = 0
        self.cap = int(cfg["models"]["max_calls_per_run"])
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return self.backend is not None and self.backend != "packets"

    @property
    def backend_name(self) -> str:
        if self.backend is None:
            return "none"
        return self.backend if isinstance(self.backend, str) else self.backend.name

    def model_id(self, alias: str) -> str:
        key = MODEL_ALIASES.get(alias.lower())
        return self.cfg["models"][key] if key else alias

    def complete(self, system: str, user: str, model: str = "cheap", max_tokens: int = 2000) -> str:
        if not self.available:
            raise NoBackend(
                f"no model backend available (backend={self.backend_name}); configure "
                "[models].backend, install Claude Code, or set ANTHROPIC_API_KEY"
            )
        with self._lock:
            if self.calls >= self.cap:
                raise CallCapReached(f"reached models.max_calls_per_run ({self.cap})")
            self.calls += 1
        mid = self.model_id(model)
        reply = self.backend.complete(system, user, mid, max_tokens)
        self.store.add_usage(self.backend.name, mid, reply.tokens_in, reply.tokens_out)
        return reply.text


def extract_json(text: str):
    """The first JSON object or array in a model reply (tolerates code fences and prose)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else t
        t = t.rsplit("```", 1)[0]
    for opener, closer in (("{", "}"), ("[", "]")):
        start = t.find(opener)
        end = t.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(t[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError(f"model reply was not JSON: {text[:200]}")
