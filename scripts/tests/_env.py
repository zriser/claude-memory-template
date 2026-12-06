"""Test isolation. Every test module imports this FIRST, before any script.

The scripts read their configuration at import time, so this pins everything
to throwaway locations: no config file, a temp state dir (locks, capture
offsets), Ollama off (no network), no real `claude` CLI, no compile spawns.
Nothing a test does can touch your real vault state, ~/.claude or the network.
"""
import os
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="claude-memory-tests-"))

os.environ["CLAUDE_MEMORY_CONFIG"] = str(ROOT / "no-such-config")
os.environ["CLAUDE_MEMORY_STATE_DIR"] = str(ROOT / "state")
os.environ["CLAUDE_MEMORY_OLLAMA"] = "off"
os.environ["CLAUDE_MEMORY_CLAUDE_CLI"] = str(ROOT / "no-such-claude")
os.environ["FLUSH_NO_COMPILE"] = "1"
for _k in ("OLLAMA_HOST", "CLAUDE_MEMORY_PIPELINE", "CLAUDE_MEMORY_WORKER",
           "CLAUDE_MEMORY_WORKER_REGISTRY", "CLAUDE_MEMORY_COWORK_ROOT",
           "CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS", "CLAUDE_MEMORY_PROJECTS_DIR", "CLAUDE_MEMORY_PUSH",
           "ANTHROPIC_API_KEY"):
    os.environ.pop(_k, None)

SCRIPTS = Path(__file__).resolve().parent.parent
# So a test module can `import utils` even when it runs on its own.
import sys as _sys  # noqa: E402

if str(SCRIPTS) not in _sys.path:
    _sys.path.insert(0, str(SCRIPTS))


def load(name: str, filename: str):
    """Import a script whose filename isn't a valid module name."""
    import importlib.util
    import sys

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
