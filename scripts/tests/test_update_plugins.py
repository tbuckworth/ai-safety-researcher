"""Install Researcher from a local Git release with isolated client profiles."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from update_plugins import check_files, lock_directory, update_runner


def command(*args, cwd=None, env=None):
    return subprocess.run(args, cwd=cwd, env=env, check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


class UpdateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "source"
        self.repo.mkdir()
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.tmp / "home"),
            "TMPDIR": str(self.tmp),
            "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"),
            "CODEX_HOME": str(self.tmp / "codex"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": os.devnull,
            "RESEARCHER_HOST_ALIASES": "other=desktop",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "HTTP_PROXY": "http://127.0.0.1:1",
        }
        Path(self.env["HOME"]).mkdir()
        Path(self.env["CODEX_HOME"]).mkdir()
        command("git", "init", "-q", "-b", "main", self.repo, env=self.env)

    def git(self, *args, repo=None):
        return command("git", "-C", repo or self.repo, *args, env=self.env).strip()

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "release")
        return self.git("rev-parse", "HEAD")

    def test_scheduled_fast_forward_preserves_active_dirty_and_divergent_checkouts(self):
        payload = self.repo / "payload"
        payload.write_text("old")
        old = self.commit()
        checkout = self.tmp / "scheduled"
        command("git", "clone", "-q", self.repo.as_uri(), checkout, env=self.env)
        payload.write_text("new")
        new = self.commit()
        with lock_directory(checkout), self.assertRaisesRegex(ValueError, "busy"):
            update_runner(checkout, self.repo.as_uri(), new)
        (checkout / "payload").write_text("in progress")
        with self.assertRaisesRegex(ValueError, "clean main"):
            update_runner(checkout, self.repo.as_uri(), new)
        self.assertEqual((checkout / "payload").read_text(), "in progress")
        self.assertEqual(self.git("rev-parse", "HEAD", repo=checkout), old)
        self.git("restore", "payload", repo=checkout)
        with patch.dict(os.environ, self.env, clear=True):
            update_runner(checkout, self.repo.as_uri(), new)
        self.assertEqual(self.git("rev-parse", "HEAD", repo=checkout), new)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-qm", "private work", repo=checkout)
        with self.assertRaises(subprocess.CalledProcessError):
            update_runner(checkout, self.repo.as_uri(), new)

    def test_installed_files_must_match_even_when_version_is_unchanged(self):
        file = self.repo / "commands/researcher.md"
        file.parent.mkdir()
        file.write_text("current")
        cache = self.tmp / "cache"
        shutil.copytree(self.repo / "commands", cache / "commands")
        check_files(self.repo / "commands", cache / "commands")
        (cache / "commands/researcher.md").write_text("stale")
        with self.assertRaisesRegex(ValueError, "differs"):
            check_files(self.repo / "commands", cache / "commands")

    @unittest.skipUnless(shutil.which("codex") and shutil.which("claude"), "both native plugin CLIs required")
    def test_both_clients_refresh_from_one_clean_release_and_installed_command_repeats(self):
        # Only local Git/file marketplaces are reachable. Use each real plugin
        # manager's isolated profile and leave the machine's installed plugins alone.
        for rel in ("scripts/update_plugins.py", "scripts/config.sh", "scripts/researcher_files.py",
                    ".claude-plugin/plugin.json", ".codex-plugin/plugin.json", "config/researcher.env",
                    "commands/researcher.md", "skills/researcher/SKILL.md"):
            destination = self.repo / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / rel, destination)
        manifests = [self.repo / f".{client}-plugin/plugin.json" for client in ("claude", "codex")]
        original = [json.loads(path.read_text()) for path in manifests]
        for path, content in zip(manifests, original):
            write_json(path, dict(content, version="0.1.0"))
        command_file = self.repo / "commands/researcher.md"
        command_file.write_text("Earlier workflow.")
        self.commit()
        market = self.tmp / "market"
        write_json(market / ".claude-plugin/marketplace.json", {
            "name": "custom-plugins", "owner": {"name": "Fixture"}, "plugins": [
                {"name": "researcher", "source": {"source": "url", "url": self.repo.as_uri()}}]})
        write_json(market / ".agents/plugins/marketplace.json", {
            "name": "custom-plugins-codex", "interface": {"displayName": "Fixture"}, "plugins": [
                {"name": "researcher", "source": {"source": "local", "path": "./plugins/researcher"},
                 "category": "Education", "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"}}]})
        link = market / "plugins/researcher"
        link.parent.mkdir()
        link.symlink_to(self.repo)

        def run(*args, cwd=None):
            return command(*args, cwd=cwd or self.tmp, env=self.env)
        for client in ("claude", "codex"):
            run(client, "plugin", "marketplace", "add", market)
        run("claude", "plugin", "install", "researcher@custom-plugins")
        project = self.tmp / "project"
        project.mkdir()
        run("claude", "plugin", "install", "--scope", "project", "researcher@custom-plugins", cwd=project)
        run("codex", "plugin", "add", "researcher@custom-plugins-codex")

        command_file.write_text("New workflow.")
        for path, content in zip(manifests, original):
            write_json(path, content)
        revision = self.commit()
        # The old marketplace links to a dirty checkout, including private run output.
        private = self.tmp / "private"
        private.mkdir()
        (self.repo / "output").symlink_to(private)
        command_file.write_text("Local edits.")
        run(self.repo / "scripts/update_plugins.py")
        launcher = Path(self.env["HOME"]) / ".local/bin/researcher-update"
        run(launcher)
        self.assertEqual(link.resolve().name, revision)
        self.assertFalse((link / "output").exists())
        self.assertFalse((link / ".git").exists())
        self.assertEqual(command_file.read_text(), "Local edits.")
        rows = json.loads(run("claude", "plugin", "list", "--json", cwd=project))
        self.assertEqual({r["scope"] for r in rows if r["id"] == "researcher@custom-plugins"}, {"user", "project"})
        codex = Path(self.env["CODEX_HOME"]) / "plugins/cache/custom-plugins-codex/researcher" / original[1]["version"]
        for installed in [codex] + [Path(r["installPath"]) for r in rows if r["id"] == "researcher@custom-plugins"]:
            self.assertEqual((installed / "commands/researcher.md").read_text(), "New workflow.")
            self.assertFalse((installed / "output").exists())
