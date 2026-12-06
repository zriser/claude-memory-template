"""End to end on a fresh vault: setup-new-vault.sh builds the full taxonomy and
is idempotent; a fresh vault passes its own checks; the archive lifecycle,
/pickup, the drift alert, install-timers rendering and the optional repo audit
all work against it.

Everything runs with HOME pointed at a temp dir, --no-venv (no pip, no network)
and no settings merge, links or timers. Nothing touches your real ~/.claude,
~/.config or systemd.

Run: python3 -m unittest discover -s scripts/tests
"""
from __future__ import annotations

import datetime
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _env  # noqa: E402

REPO = _env.SCRIPTS.parent
TAXONOMY = [
    "brain/people", "brain/vendors", "brain/decisions", "brain/architecture", "brain/ops",
    "brain/concepts", "brain/reference", "brain/mcp-servers", "brain/skills",
    "patterns", "mistakes", "wiki", "daily", "raw", "work/active", "work/archive",
    "work/working", "work/pickup", "sessions", "templates", "dashboard", "dropzone",
    "dropzone/private", "scripts/systemd", "scripts/tests", ".claude/agents", ".claude/commands",
]
SEEDS = ["MEMORY.md", "CLAUDE.md", ".claude/CLAUDE.md", "brain/reference/structure-map.md",
         "sessions/compile-log.md", "wiki/index.md", "brain/mcp-servers/index.md",
         "brain/skills/index.md", ".pii-denylist", ".pii-denylist.example",
         "hooks/settings.generated.json", ".gitignore"]


def _snapshot(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if ".git" in p.relative_to(root).parts or "__pycache__" in p.parts:
            continue
        rel = str(p.relative_to(root))
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
    return out


class FreshVault(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="vault-lifecycle-"))
        cls.home = cls.tmp / "home"
        cls.home.mkdir()
        cls.vault = cls.tmp / "vault"
        cls.env = {k: v for k, v in os.environ.items()
                   if k not in ("CLAUDE_MEMORY_PIPELINE", "CLAUDE_MEMORY_WORKER")}
        cls.env.update({"HOME": str(cls.home),
                        "CLAUDE_MEMORY_CONFIG": str(cls.home / ".config/claude-memory/env"),
                        "CLAUDE_MEMORY_STATE_DIR": str(cls.tmp / "state"),
                        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})
        cls.first = cls.setup_run()
        cls.snap1 = _snapshot(cls.vault)
        cls.second = cls.setup_run()
        cls.snap2 = _snapshot(cls.vault)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def setup_run(cls):
        return subprocess.run(
            ["bash", str(REPO / "setup-new-vault.sh"), "--vault", str(cls.vault), "--yes",
             "--no-venv", "--owner", "Alex Example"],
            capture_output=True, text=True, timeout=120, env=cls.env, stdin=subprocess.DEVNULL)

    def py(self, script: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.vault / "scripts" / script), *args],
                              capture_output=True, text=True, timeout=120, env=self.env,
                              cwd=str(self.vault), stdin=subprocess.DEVNULL)

    # ── setup ───────────────────────────────────────────────────────────────
    def test_setup_succeeds_twice_and_is_idempotent(self):
        self.assertEqual(self.first.returncode, 0, self.first.stdout + self.first.stderr)
        self.assertEqual(self.second.returncode, 0, self.second.stdout + self.second.stderr)
        self.assertEqual(self.snap1, self.snap2)

    def test_taxonomy_and_seeds(self):
        for d in TAXONOMY:
            self.assertTrue((self.vault / d).is_dir(), d)
        for f in SEEDS:
            self.assertTrue((self.vault / f).is_file(), f)
        self.assertIn("## Learned (auto)",
                      (self.vault / "brain/reference/structure-map.md").read_text())
        self.assertIn("## Active Projects", (self.vault / "MEMORY.md").read_text())
        self.assertIn("Alex Example", (self.vault / "CLAUDE.md").read_text())
        self.assertEqual(oct((self.vault / ".pii-denylist").stat().st_mode & 0o777), "0o600")

    def test_pre_commit_guard_installed(self):
        hook = self.vault / ".git" / "hooks" / "pre-commit"
        self.assertTrue(os.access(hook, os.X_OK))
        self.assertIn("precommit-pii-check.sh", hook.read_text())
        # The wrapper execs the guard directly, so it must stay executable.
        self.assertTrue(os.access(self.vault / "scripts" / "precommit-pii-check.sh", os.X_OK))

    def test_nothing_written_outside_vault_but_config(self):
        made = sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*") if p.is_file())
        self.assertEqual(made, [".config/claude-memory/env"])

    def test_commands_point_at_this_vault(self):
        text = (self.vault / ".claude/commands/recall.md").read_text()
        self.assertIn(str(self.vault) + "/scripts/recall.py", text)
        self.assertNotIn("~/claude-memory", text)

    def test_generated_hooks_use_real_paths(self):
        import json
        hooks = json.loads((self.vault / "hooks/settings.generated.json").read_text())["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "PreCompact", "SessionEnd", "PreToolUse"})
        for groups in hooks.values():
            for g in groups:
                for h in g["hooks"]:
                    self.assertNotIn("~/claude-memory", h["command"])
                    self.assertIn(str(self.vault), h["command"])
        self.assertEqual(hooks["PreToolUse"][0]["matcher"], "Write|Edit|MultiEdit")

    # ── a fresh vault passes its own checks ────────────────────────────────
    def test_self_check(self):
        drift = self.py("check-vault-drift.py")
        self.assertEqual(drift.returncode, 0, drift.stdout + drift.stderr)
        self.assertIn("clean", drift.stdout)
        lint = self.py("lint.py")
        self.assertEqual(lint.returncode, 0, lint.stderr)
        self.assertIn("Total issues: 0", lint.stdout)
        mover = self.py("archive-mover.py")
        self.assertEqual(mover.returncode, 0, mover.stderr)
        start = subprocess.run([sys.executable, str(self.vault / "scripts/session-start.py")],
                               input='{"cwd": "/tmp"}', capture_output=True, text=True,
                               timeout=60, env=self.env)
        self.assertEqual(start.returncode, 0, start.stderr)
        self.assertIn("## Memory Index", start.stdout)
        recall = self.py("recall.py", "structure map", "-k", "3")
        self.assertEqual(recall.returncode, 0, recall.stdout)
        self.assertIn("brain/reference/structure-map.md", recall.stdout)
        self.assertIn("keyword search only", recall.stdout)


class Lifecycle(unittest.TestCase):
    """Archive moves, pickup and the drift alert, on a vault built by setup."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault-ops-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "home").mkdir()
        self.vault = self.tmp / "vault"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("CLAUDE_MEMORY_PIPELINE", "CLAUDE_MEMORY_WORKER")}
        self.env.update({"HOME": str(self.tmp / "home"),
                         "CLAUDE_MEMORY_CONFIG": str(self.tmp / "no-config"),
                         "CLAUDE_MEMORY_STATE_DIR": str(self.tmp / "state")})
        r = subprocess.run(["bash", str(REPO / "setup-new-vault.sh"), "--vault", str(self.vault),
                            "--yes", "--no-venv"], capture_output=True, text=True, timeout=120,
                           env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def write(self, rel: str, text: str) -> Path:
        p = self.vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def py(self, script: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.vault / "scripts" / script), *args],
                              capture_output=True, text=True, timeout=120, env=self.env,
                              stdin=subprocess.DEVNULL)

    def test_archive_and_resurrect(self):
        mem = self.vault / "MEMORY.md"
        mem.write_text(mem.read_text().replace(
            "## Active Projects\n", "## Active Projects\n- [garden-planner](work/active/garden-planner.md) — demo\n"))
        self.write("work/active/garden-planner.md",
                   "---\ntitle: garden-planner\nstatus: archived\narchived_at: 2025-06-01\n---\nDone.\n")
        self.write("brain/decisions/raised-beds.md",
                   "---\ntitle: raised beds\n---\nSee [[work/active/garden-planner]].\n")
        self.assertEqual(self.py("archive-mover.py").returncode, 0)
        moved = self.vault / "work/archive/2025/garden-planner.md"
        self.assertTrue(moved.exists())
        self.assertNotIn("garden-planner", mem.read_text())
        self.assertIn("[[work/archive/2025/garden-planner]]",
                      (self.vault / "brain/decisions/raised-beds.md").read_text())
        # Resurrect: the agent flips status back; the mover brings it home and re-indexes.
        moved.write_text(moved.read_text().replace("status: archived", "status: active"))
        self.assertEqual(self.py("archive-mover.py").returncode, 0)
        self.assertTrue((self.vault / "work/active/garden-planner.md").exists())
        self.assertIn("work/active/garden-planner", mem.read_text())

    def test_archiving_a_prefix_slug_leaves_the_longer_one_alone(self):
        mem = self.vault / "MEMORY.md"
        mem.write_text(mem.read_text().replace(
            "## Active Projects\n",
            "## Active Projects\n- [app](work/active/app.md) — old one\n"
            "- [app-v2](work/active/app-v2.md) — the live one\n"))
        self.write("work/active/app.md",
                   "---\ntitle: app\nstatus: archived\narchived_at: 2025-06-01\n---\nDone.\n")
        self.write("work/active/app-v2.md", "---\ntitle: app-v2\nstatus: active\n---\nLive.\n")
        ref = self.write("brain/decisions/rewrite.md",
                         "---\ntitle: rewrite\n---\nOld: [[work/active/app]], [[work/active/app|the app]], "
                         "(work/active/app.md).\nNew: [[work/active/app-v2]] and (work/active/app-v2.md).\n")
        self.assertEqual(self.py("archive-mover.py").returncode, 0)
        self.assertTrue((self.vault / "work/archive/2025/app.md").exists())
        self.assertTrue((self.vault / "work/active/app-v2.md").exists())
        text = mem.read_text()
        self.assertIn("work/active/app-v2.md", text)
        self.assertNotIn("(work/active/app.md)", text)
        body = ref.read_text()
        self.assertIn("[[work/archive/2025/app]]", body)
        self.assertIn("[[work/archive/2025/app|the app]]", body)
        self.assertIn("(work/archive/2025/app.md)", body)
        self.assertIn("[[work/active/app-v2]]", body)
        self.assertIn("(work/active/app-v2.md)", body)
        self.assertNotIn("archive/2025/app-v2", body)

    def test_escaped_pipe_alias_in_a_table_is_rewritten(self):
        self.write("work/active/garden.md",
                   "---\ntitle: garden\nstatus: archived\narchived_at: 2025-06-01\n---\nDone.\n")
        ref = self.write("dashboard/projects.md",
                         "| project | note |\n|---|---|\n| garden | [[work/active/garden\\|the garden]] |\n")
        self.assertEqual(self.py("archive-mover.py").returncode, 0)
        self.assertIn("[[work/archive/2025/garden\\|the garden]]", ref.read_text())

    def test_prefix_slug_still_gets_indexed(self):
        mem = self.vault / "MEMORY.md"
        mem.write_text(mem.read_text().replace(
            "## Active Projects\n", "## Active Projects\n- [app-v2](work/active/app-v2.md) — live\n"))
        self.write("work/active/app-v2.md", "---\ntitle: app-v2\nstatus: active\n---\nx\n")
        self.write("work/active/app.md", "---\ntitle: app\nstatus: active\n---\nx\n")
        self.py("archive-mover.py")
        self.assertIn("(work/active/app.md)", mem.read_text())

    def test_unindexed_active_note_gets_a_stub(self):
        self.write("work/active/bird-feeder.md", "---\ntitle: bird-feeder\nstatus: active\n---\nx\n")
        self.py("archive-mover.py")
        self.assertIn("work/active/bird-feeder", (self.vault / "MEMORY.md").read_text())

    def test_pickup_save_count_clear(self):
        self.write("work/active/recipe-app.md", "---\ntitle: recipe-app\n---\nx\n")
        self.assertEqual(self.py("pickup.py", "--slugs").stdout.split(), ["recipe-app"])
        self.assertEqual(self.py("pickup.py", "--count").stdout, "")
        self.write("work/pickup/recipeapp.md",
                   f"---\nproject: recipeapp\nsaved: {datetime.date.today().isoformat()}T09:00\n---\n"
                   "**Resume point:** finish the importer\n")
        self.assertIn("1 saved pickup", self.py("pickup.py", "--count").stdout)
        listing = self.py("pickup.py").stdout
        self.assertIn("recipe-app", listing)  # drifted slug anchored to the active stem
        self.assertIn("finish the importer", listing)
        self.assertEqual(self.py("pickup.py", "--clear", "recipe-app").returncode, 0)
        self.assertEqual(self.py("pickup.py", "--count").stdout, "")

    def test_pickup_aliases(self):
        self.write("work/active/home-server.md", "---\ntitle: home-server\n---\nx\n")
        self.write("work/project-aliases.json", '{"nas-rebuild": "home-server"}')
        self.write("work/pickup/nas-rebuild.md", "---\nproject: nas-rebuild\nsaved: 2026-01-01T09:00\n---\nx\n")
        self.assertIn("home-server", self.py("pickup.py").stdout)

    def test_drift_alert_written_and_cleared(self):
        p = self.write("brain/ops/router-firmware.md",
                       "---\ntitle: router firmware\ncreated: 2025-01-01\nupdated: 2025-01-01\n"
                       "review-by: 2025-02-01\n---\nPinned to the current release.\n")
        self.py("check-vault-drift.py")
        alert = self.vault / "ALERT-vault-drift.md"
        self.assertTrue(alert.exists())
        self.assertIn("router-firmware", alert.read_text())
        p.write_text(p.read_text().replace("review-by: 2025-02-01\n", ""))
        self.py("check-vault-drift.py")
        self.assertFalse(alert.exists())


class SetupOptions(unittest.TestCase):
    """The options that touch ~/.claude, --update and bootstrap-memory.sh,
    all under a temp HOME. Each runs twice to prove it is idempotent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vault-opts-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.vault = self.tmp / "vault"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("CLAUDE_MEMORY_PIPELINE", "CLAUDE_MEMORY_WORKER")}
        self.env.update({"HOME": str(self.home),
                         "CLAUDE_MEMORY_CONFIG": str(self.home / ".config/claude-memory/env"),
                         "CLAUDE_MEMORY_STATE_DIR": str(self.tmp / "state")})

    def setup(self, *opts: str, script: Path | None = None, cwd: Path | None = None):
        cmd = ["bash", str(script or REPO / "setup-new-vault.sh")]
        if script is None:
            cmd += ["--vault", str(self.vault), "--yes"]
        cmd += ["--no-venv", *opts]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=self.env,
                           stdin=subprocess.DEVNULL, cwd=str(cwd or self.tmp))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def test_merge_settings_keeps_existing_and_never_duplicates(self):
        import json
        settings = self.home / ".claude" / "settings.json"
        mine = {"model": "example-model", "permissions": {"allow": ["Bash(ls:*)"]},
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo done"}]}],
                          "SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}
        settings.write_text(json.dumps(mine))
        self.setup("--merge-settings")
        self.setup("--merge-settings")
        s = json.loads(settings.read_text())
        self.assertEqual(s["model"], "example-model")
        self.assertEqual(s["permissions"], mine["permissions"])
        self.assertEqual(s["hooks"]["Stop"], mine["hooks"]["Stop"])
        self.assertIn("echo hi", json.dumps(s["hooks"]["SessionStart"]))
        for event in ("SessionStart", "PreCompact", "SessionEnd", "PreToolUse"):
            ours = [g for g in s["hooks"][event] if str(self.vault) + "/scripts/" in json.dumps(g)]
            self.assertEqual(len(ours), 1, event)
        self.assertTrue(list(settings.parent.glob("settings.json.bak-*")))

    def test_merge_settings_replaces_an_old_vault_path(self):
        import json
        settings = self.home / ".claude" / "settings.json"
        old = "/old/place/claude-memory/scripts/"
        mine = {"hooks": {
            "SessionStart": [{"matcher": "", "hooks": [
                {"type": "command", "command": f"python3 {old}session-start.py"},
                {"type": "command", "command": "echo unrelated"}]}],
            "PreCompact": [{"matcher": "", "hooks": [
                {"type": "command", "command": f"python3 {old}pre-compact-backup.py"}]}],
            "SessionEnd": [{"matcher": "", "hooks": [
                {"type": "command", "command": f"bash -c 'python3 {old}flush.py &'"}]}],
            "PreToolUse": [{"matcher": "Write|Edit", "hooks": [
                {"type": "command", "command": f"python3 {old}pretooluse-pii-guard.py"}]},
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "my-bash-check"}]}],
        }}
        settings.write_text(json.dumps(mine))
        self.setup("--merge-settings")
        text = settings.read_text()
        self.assertNotIn("/old/place", text)
        s = json.loads(text)
        for event in ("SessionStart", "PreCompact", "SessionEnd", "PreToolUse"):
            ours = [g for g in s["hooks"][event] if str(self.vault) + "/scripts/" in json.dumps(g)]
            self.assertEqual(len(ours), 1, event)
        self.assertIn("echo unrelated", json.dumps(s["hooks"]["SessionStart"]))
        self.assertIn("my-bash-check", json.dumps(s["hooks"]["PreToolUse"]))
        guard = [g for g in s["hooks"]["PreToolUse"] if "pii-guard" in json.dumps(g)]
        self.assertEqual(guard[0]["matcher"], "Write|Edit|MultiEdit")
        self.assertEqual([p.name for p in settings.parent.glob(".settings.*.tmp")], [])

    def test_merge_settings_only_replaces_claude_memory_installs(self):
        import json
        settings = self.home / ".claude" / "settings.json"
        mine_proj = self.home / "myproj" / "scripts"
        mine_proj.mkdir(parents=True)
        (mine_proj / "flush.py").write_text("# the user's own flush\n")
        old_install = self.tmp / "notes-old"      # a moved vault, not named claude-memory
        (old_install / "scripts").mkdir(parents=True)
        for m in ("scripts/utils.py", "scripts/session-start.py", "setup-new-vault.sh"):
            (old_install / m).write_text("# marker\n")
        unrelated = [
            "python3 ~/myproj/scripts/flush.py --mine",
            "python3 /opt/tools/scripts/flush.py",
        ]
        old_cmd = f"bash -c 'python3 {old_install}/scripts/flush.py &'"
        settings.write_text(json.dumps({"hooks": {"SessionEnd": [
            {"matcher": "", "hooks": [{"type": "command", "command": c} for c in unrelated]},
            {"matcher": "", "hooks": [{"type": "command", "command": old_cmd}]},
        ]}}))
        r = self.setup("--merge-settings")
        text = settings.read_text()
        for c in unrelated:
            self.assertIn(json.dumps(c), text)
            self.assertNotIn(f"replaced  SessionEnd: {c}", r.stdout)
        self.assertNotIn(str(old_install), text)
        self.assertIn(f"replaced  SessionEnd: {old_cmd}", r.stdout)
        ours = [g for g in json.loads(text)["hooks"]["SessionEnd"]
                if str(self.vault) + "/scripts/" in json.dumps(g)]
        self.assertEqual(len(ours), 1)

    def test_merge_settings_malformed_file_is_left_alone(self):
        settings = self.home / ".claude" / "settings.json"
        bad = '{"model": "x",, }\n'
        settings.write_text(bad)
        r = self.setup("--merge-settings")
        self.assertIn("not valid JSON", r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(settings.read_text(), bad)
        backups = list(settings.parent.glob("settings.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), bad)

    def test_unchanged_settings_are_not_rewritten(self):
        self.setup("--merge-settings")
        settings = self.home / ".claude" / "settings.json"
        first = settings.read_text()
        r = self.setup("--merge-settings")
        self.assertIn("already wired", r.stdout)
        self.assertEqual(settings.read_text(), first)

    def test_bad_vault_paths_are_refused_before_anything_is_created(self):
        for name in ("has space", "a&b", "a|b", "back\\slash"):
            target = self.tmp / name
            r = subprocess.run(["bash", str(REPO / "setup-new-vault.sh"), "--vault", str(target),
                                "--yes", "--no-venv"], capture_output=True, text=True,
                               timeout=60, env=self.env, stdin=subprocess.DEVNULL)
            self.assertNotEqual(r.returncode, 0, name)
            self.assertIn("must not contain", r.stderr, name)
            self.assertFalse(target.exists(), name)

    def test_merge_settings_follows_a_symlinked_settings_file(self):
        import json
        real_dir = self.tmp / "dotfiles"
        real_dir.mkdir()
        real = real_dir / "claude-settings.json"
        real.write_text(json.dumps({"model": "example-model"}))
        link = self.home / ".claude" / "settings.json"
        link.symlink_to(real)
        inode = real.stat().st_ino
        self.setup("--merge-settings")
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), real.resolve())
        s = json.loads(real.read_text())
        self.assertEqual(s["model"], "example-model")
        self.assertIn("SessionEnd", s["hooks"])
        self.assertNotEqual(real.stat().st_ino, inode)  # replaced atomically, not rewritten in place
        self.assertEqual([p.name for p in real_dir.glob(".settings.*.tmp")], [])

    def test_links_never_clobber_and_are_idempotent(self):
        claude_md = self.home / ".claude" / "CLAUDE.md"
        claude_md.write_text("my own global rules\n")
        (self.home / ".claude" / "commands").mkdir()
        own_cmd = self.home / ".claude" / "commands" / "recall.md"
        own_cmd.write_text("my own recall\n")
        self.setup("--link-claude-md", "--link-commands")
        self.setup("--link-claude-md", "--link-commands")
        self.assertFalse(claude_md.is_symlink())
        self.assertEqual(claude_md.read_text(), "my own global rules\n")
        self.assertFalse(own_cmd.is_symlink())
        self.assertEqual(own_cmd.read_text(), "my own recall\n")
        pickup = self.home / ".claude" / "commands" / "pickup.md"
        self.assertTrue(pickup.is_symlink())
        self.assertEqual(pickup.resolve(), (self.vault / ".claude/commands/pickup.md").resolve())
        agent = self.home / ".claude" / "agents" / "memory-auditor.md"
        self.assertTrue(agent.is_symlink())
        self.assertFalse((self.home / ".claude" / "commands" / "README.md").exists())

    def test_fresh_claude_md_link(self):
        self.setup("--link-claude-md")
        link = self.home / ".claude" / "CLAUDE.md"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), (self.vault / "CLAUDE.md").resolve())

    def test_update_refreshes_system_files_and_keeps_notes(self):
        self.setup()
        note = self.vault / "brain/decisions/keep-me.md"
        note.write_text("---\ntitle: keep me\n---\nmine\n")
        mem = self.vault / "MEMORY.md"
        mem.write_text(mem.read_text() + "- [keep-me](brain/decisions/keep-me.md) — mine\n")
        mem_before = mem.read_text()
        claude_before = (self.vault / "CLAUDE.md").read_text() + "edited\n"
        (self.vault / "CLAUDE.md").write_text(claude_before)
        stale = self.vault / "scripts/recall.py"
        stale.write_text("# an old version\n")
        self.setup()  # without --update an existing script is left alone
        self.assertEqual(stale.read_text(), "# an old version\n")
        self.setup("--update")
        self.assertEqual(stale.read_bytes(), (REPO / "scripts/recall.py").read_bytes())
        self.assertEqual(note.read_text(), "---\ntitle: keep me\n---\nmine\n")
        self.assertEqual(mem.read_text(), mem_before)
        self.assertEqual((self.vault / "CLAUDE.md").read_text(), claude_before)
        self.assertIn(str(self.vault), (self.vault / ".claude/commands/recall.md").read_text())

    def test_bootstrap_from_another_directory(self):
        self.setup()
        boot = self.vault / "bootstrap-memory.sh"
        self.assertTrue(boot.exists())
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        before = _snapshot(self.vault)
        self.setup(script=boot, cwd=elsewhere)
        self.setup(script=boot, cwd=elsewhere)
        self.assertEqual(_snapshot(self.vault), before)
        self.assertEqual(list(elsewhere.iterdir()), [])


class TimersAndAudit(unittest.TestCase):
    def test_install_timers_render_mode(self):
        out = Path(tempfile.mkdtemp(prefix="units-"))
        self.addCleanup(shutil.rmtree, out, True)
        r = subprocess.run(["bash", str(REPO / "scripts/install-timers.sh"), "--render", str(out),
                            "--python", "/usr/bin/python3", "--with-repo-audit"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        names = sorted(p.name for p in out.iterdir())
        self.assertEqual(len(names), 10, names)
        for p in out.iterdir():
            text = p.read_text()
            self.assertNotIn("@VAULT@", text)
            self.assertNotIn("@PYTHON@", text)
        svc = (out / "claude-memory-compile.service").read_text()
        self.assertIn("Environment=CLAUDE_MEMORY_EMBED_BY_UNIT=1", svc)
        self.assertIn("curate.py --commit-only", svc)
        self.assertIn("SuccessExitStatus=0 1", (out / "claude-memory-gapcheck.service").read_text())

    def test_repo_audit_off_by_default_and_works_when_set(self):
        tmp = Path(tempfile.mkdtemp(prefix="repo-audit-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_MEMORY_PROJECTS_DIR"}
        r = subprocess.run([sys.executable, str(REPO / "scripts/repo-audit.py"), "--dry-run"],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 0)
        self.assertIn("not set", r.stdout)
        repo = tmp / "projects" / "demo"
        repo.mkdir(parents=True)
        g = dict(env, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                 GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        subprocess.run(["git", "init", "-q"], cwd=repo, env=g)
        (repo / "a.txt").write_text("a")
        subprocess.run(["git", "add", "a.txt"], cwd=repo, env=g)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=g)
        (repo / "b.txt").write_text("b")
        r = subprocess.run([sys.executable, str(REPO / "scripts/repo-audit.py"), "--dry-run"],
                           capture_output=True, text=True, timeout=60,
                           env=dict(env, CLAUDE_MEMORY_PROJECTS_DIR=str(tmp / "projects")))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("| demo |", r.stdout)
        self.assertIn("1 uncommitted", r.stdout)
        self.assertIn("no upstream", r.stdout)


if __name__ == "__main__":
    unittest.main()
