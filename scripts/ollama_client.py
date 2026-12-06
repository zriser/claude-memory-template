#!/usr/bin/env python3
"""
ollama_client.py — Thin Ollama HTTP client for claude-memory scripts.

OPTIONAL. Ollama powers three extras: the semantic leg of /recall, the dedup
hint flush.py writes into daily logs, and flush's Tier 0 local extraction.
Everything works without it (recall falls back to its keyword leg).

It is OFF unless you turn it on, and off means no network call at all:
    OLLAMA_HOST=http://host:11434   use exactly this server (authoritative)
    CLAUDE_MEMORY_OLLAMA=auto       probe localhost, host.docker.internal and
                                    the default gateway (WSL → Windows host)
    CLAUDE_MEMORY_OLLAMA=off        force off, even if OLLAMA_HOST is set
Embedding model: CLAUDE_MEMORY_EMBED_MODEL (default nomic-embed-text).

Stdlib-only so it can run from SessionEnd hooks without a venv.

Public surface:
    enabled()                           -> bool  is Ollama configured at all
    host()                              -> str   resolved base URL (cached)
    embed(text, model=...)              -> list[float]
    embed_batch(texts, model=...)       -> list[list[float]]
    generate(prompt, model, **opts)     -> str   non-streaming text completion
    list_models()                       -> list[dict]
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import urllib.error
import urllib.request

DEFAULT_EMBED_MODEL = os.environ.get("CLAUDE_MEMORY_EMBED_MODEL", "nomic-embed-text")
DEFAULT_PORT = 11434
TIMEOUT_SECONDS = 60

_host_cache: str | None = None
_host_error: str | None = None  # failures are cached too: one probe per process

_OFF = {"0", "off", "false", "no", "disabled"}
_ON = {"1", "on", "true", "yes", "auto"}


class OllamaError(RuntimeError):
    pass


def _mode() -> str:
    return os.environ.get("CLAUDE_MEMORY_OLLAMA", "").strip().lower()


def enabled() -> bool:
    """True when Ollama is configured: OLLAMA_HOST set, or CLAUDE_MEMORY_OLLAMA=auto.

    False means every call below raises OllamaError immediately, without
    touching the network.
    """
    mode = _mode()
    if mode in _OFF:
        return False
    return bool(os.environ.get("OLLAMA_HOST", "").strip()) or mode in _ON


def _probe(base: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"{base}/api/tags", timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, socket.timeout, ConnectionError):
        return False


def _default_gateway_ip() -> str | None:
    try:
        out = subprocess.check_output(["ip", "route", "show"], text=True, timeout=2)
    except (subprocess.SubprocessError, FileNotFoundError):
        return None
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] == "default" and len(parts) >= 3:
            return parts[2]
    return None


def host() -> str:
    """Resolve and cache the Ollama base URL (or the reason there isn't one)."""
    global _host_cache, _host_error
    if _host_cache:
        return _host_cache
    if _host_error:
        raise OllamaError(_host_error)
    if not enabled():
        _host_error = ("Ollama is not configured (set OLLAMA_HOST, or "
                       "CLAUDE_MEMORY_OLLAMA=auto to probe for it)")
        raise OllamaError(_host_error)

    # If OLLAMA_HOST is explicitly set, treat it as authoritative — do not
    # silently fall back to other candidates if it fails to respond. That
    # matters for tests, for users pointing at a remote box, and for hooks
    # that need a deterministic failure signal.
    if env := os.environ.get("OLLAMA_HOST", "").strip():
        base = env if env.startswith("http") else f"http://{env}"
        if _probe(base):
            _host_cache = base
            return base
        _host_error = f"OLLAMA_HOST={env} is set but not reachable"
        raise OllamaError(_host_error)

    candidates = [
        f"http://localhost:{DEFAULT_PORT}",
        f"http://host.docker.internal:{DEFAULT_PORT}",
    ]
    if gw := _default_gateway_ip():
        candidates.append(f"http://{gw}:{DEFAULT_PORT}")

    for base in candidates:
        if _probe(base):
            _host_cache = base
            return base

    _host_error = (
        f"Ollama not reachable on any of: {', '.join(candidates)}. "
        "Set OLLAMA_HOST or start the daemon."
    )
    raise OllamaError(_host_error)


def _post(path: str, payload: dict, timeout: int = TIMEOUT_SECONDS) -> dict:
    url = f"{host()}{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise OllamaError(f"{path} -> HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, socket.timeout) as e:
        raise OllamaError(f"{path} -> {e}") from e


def embed(text: str, model: str = DEFAULT_EMBED_MODEL) -> list[float]:
    return embed_batch([text], model=model)[0]


def embed_batch(
    texts: list[str], model: str = DEFAULT_EMBED_MODEL
) -> list[list[float]]:
    if not texts:
        return []
    resp = _post(
        "/api/embed",
        {"model": model, "input": texts, "truncate": True},
    )
    embeddings = resp.get("embeddings")
    if not embeddings or len(embeddings) != len(texts):
        raise OllamaError(f"embed returned {len(embeddings or [])} vectors for {len(texts)} inputs")
    return embeddings


def generate(
    prompt: str,
    model: str,
    *,
    system: str | None = None,
    temperature: float = 0.2,
    num_ctx: int | None = None,
    json_mode: bool = False,
    timeout: int = TIMEOUT_SECONDS,
) -> str:
    """Non-streaming text completion.

    num_ctx:    Override the model's context window (Ollama defaults to 2048,
                which is far too small for most real prompts). Set this to
                match the model's actual capability (8192 / 16384 / 32768).
    json_mode:  When True, asks Ollama to constrain the response to valid JSON
                via `format: "json"`. Recommended for structured-extraction
                workloads — much more reliable than hoping the model emits
                clean JSON on its own.
    """
    options: dict = {"temperature": temperature}
    if num_ctx is not None:
        options["num_ctx"] = num_ctx
    payload: dict = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "options": options,
    }
    if system:
        payload["system"] = system
    if json_mode:
        payload["format"] = "json"
    resp = _post("/api/generate", payload, timeout=timeout)
    return resp.get("response", "")


def list_models() -> list[dict]:
    url = f"{host()}/api/tags"
    with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as r:
        return json.loads(r.read()).get("models", [])


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print(f"host: {host()}")
        for m in list_models():
            print(f"  {m['name']:<30} {m['details']['parameter_size']}")
        sys.exit(0)

    cmd = sys.argv[1]
    if cmd == "embed":
        vec = embed(sys.argv[2])
        print(f"dim={len(vec)} first5={[round(x, 4) for x in vec[:5]]}")
    elif cmd == "generate":
        print(generate(sys.argv[3], model=sys.argv[2]))
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        sys.exit(2)
