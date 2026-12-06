# Windows Claude Code → WSL hook bridge (optional)

Skip this folder unless you run Claude Code **natively on Windows** and keep the vault in WSL.

Claude Code has two surfaces on a Windows machine:

1. **WSL CLI** (`claude` run from a WSL shell): hooks fire normally, and nothing here is needed.
2. **Windows-native Claude Code** (`claude.exe`, or the Claude Desktop app's Code surface): it reads `C:\Users\<you>\.claude\settings.json` and writes transcripts to `C:\Users\<you>\.claude\projects\`.

The vault's automation lives in WSL. Without a bridge, Windows-side sessions get no session-start context and are captured only by the sweep, and only if you add the Windows transcript folder as an extra root (below).

## What's in this folder

| File | Purpose |
|---|---|
| `session-start.sh` | Pass-through to `session-start.py`; prints the context JSON Claude Code injects. |
| `pre-compact.sh` | Copies the transcript about to be compacted to `sessions/backup-*.jsonl`. |
| `session-end.sh` | Reads `transcript_path` from the hook payload on stdin, converts `C:\...` to `/mnt/c/...` with `wslpath`, and starts `flush.py` in the background (`nohup … &` + `disown`) so the hook returns at once. |

## Wiring it up

### 1. Install the vault in WSL first

Follow the main `README.md`. The scripts here assume the vault at `~/claude-memory/` with its venv at `~/claude-memory/.venv/`. Otherwise set `CLAUDE_MEMORY_DIR` (and `CLAUDE_MEMORY_PYTHON`) in `~/.profile`, which `bash -l` reads.

### 2. Let the sweep see Windows transcripts

The sweep is the safety net when a hook doesn't fire. Add the Windows projects folder as an extra transcript root in `~/.config/claude-memory/env`:

```bash
CLAUDE_MEMORY_EXTRA_TRANSCRIPT_ROOTS=/mnt/c/Users/<you>/.claude/projects
```

### 3. Edit `C:\Users\<you>\.claude\settings.json`

Hook `timeout` values are in **seconds**.

```json
{
  "hooks": {
    "SessionStart": [{"matcher": "", "hooks": [{
      "type": "command",
      "command": "wsl.exe -e bash -lc \"bash ~/claude-memory/scripts/windows-hooks/session-start.sh\"",
      "timeout": 15
    }]}],
    "PreCompact": [{"matcher": "", "hooks": [{
      "type": "command",
      "command": "wsl.exe -e bash -lc \"bash ~/claude-memory/scripts/windows-hooks/pre-compact.sh\"",
      "timeout": 10
    }]}],
    "SessionEnd": [{"matcher": "", "hooks": [{
      "type": "command",
      "command": "wsl.exe -e bash -lc \"bash ~/claude-memory/scripts/windows-hooks/session-end.sh\"",
      "timeout": 10
    }]}]
  }
}
```

The generous timeouts cover `wsl.exe` start-up (about 0.5–1.5 s when the distro is warm, 2–4 s cold).

### 4. Verify

Open a Windows Claude Code session, chat briefly, exit, then in WSL:

```bash
tail -20 ~/claude-memory/sessions/flush.log
ls -lt ~/claude-memory/daily/ | head
```

If today's daily log has a `**source:**` line for that session, the bridge works.

## Why these shell incantations

- **`bash -lc`** (login shell) reads `~/.profile`, where `CLAUDE_MEMORY_DIR` and friends live. The scripts read `~/.config/claude-memory/env` themselves (through `utils.py`), so a login shell is only needed for overrides set in your profile.
- **`nohup … &` + `disown`** in `session-end.sh`: `flush.py` usually takes 5–30 s and can take a few minutes on a dense transcript. A synchronous call would hit the hook timeout, so it is detached and the hook returns immediately.
- **`wslpath -a`** converts the Windows path in the payload to the POSIX path WSL Python expects.
- **`unset ANTHROPIC_API_KEY`**: hooks run after the session exits, so subscription auth works. Unsetting the key means a key left in your profile never bills pay-per-token by accident. `capture-latest.sh` does the same.

## Caveats

- **The Desktop app's Code surface fires `SessionEnd` unreliably.** Closing a tab or window often runs no hook. The 30-minute sweep (with the extra root from step 2) captures those sessions anyway; `../capture-latest.sh --root /mnt/c/Users/<you>/.claude/projects` forces it immediately.
- **The WSL distro must be able to start.** If it is stopped, `wsl.exe` cold-boots it on the first hook.
- **Both surfaces write to the same vault.** `flush.py`, `compile.py` and the sweep take file locks, so concurrent runs are safe.
- **Username.** `pre-compact.sh`'s fallback uses `WIN_USER`, defaulting to your WSL `$USER`. Set it if your Windows username differs.
