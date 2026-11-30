#!/usr/bin/env python3
"""Refresh Researcher in both registered plugin managers from the published Git source."""

import fcntl
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

# A launcher can run directly from the clean release presented to Codex.
sys.dont_write_bytecode = True
from researcher_files import read_json


def output(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def selected(rows, key, value):
    matches = [row for row in rows if row[key] == value]
    if len(matches) != 1:
        raise ValueError(f"expected one {key}={value} entry, found {len(matches)}")
    return matches[0]


@contextmanager
def lock_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"{directory} is busy; retry after the current operation") from exc
        yield
    finally:
        os.close(fd)


def point_link(link, target):
    if link.is_symlink() and link.resolve() == target.resolve():
        return
    if link.exists() and not link.is_symlink():
        raise ValueError(f"cannot replace ordinary file or directory at {link}")
    link.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=link.parent) as scratch:
        change = Path(scratch) / "link"
        change.symlink_to(target)
        change.replace(link)


def check_files(source, installed):
    """Compare all tracked release files, including executable permissions."""
    for path in source.rglob("*"):
        if path.is_file():
            relative = path.relative_to(source)
            copy = installed / relative
            if (not copy.is_file() or path.read_bytes() != copy.read_bytes()
                    or bool(path.stat().st_mode & stat.S_IXUSR) != bool(copy.stat().st_mode & stat.S_IXUSR)):
                raise ValueError(f"{installed} differs from the release at {relative}; "
                                 "check the marketplace source and release versions")
    for directory in ("agents", "commands", "skills", "scripts"):
        for path in (installed / directory).rglob("*"):
            relative = path.relative_to(installed)
            if (path.is_file() and "__pycache__" not in relative.parts
                    and path.name != ".DS_Store" and not (source / relative).is_file()):
                raise ValueError(f"unexpected installed plugin file: {path}")


def stage_release(repository, releases, scratch):
    git = scratch / "repository"
    subprocess.run(["git", "clone", "--quiet", "--bare", "--depth=1", "--", repository, git], check=True)
    revision = output("git", "-C", git, "rev-parse", "HEAD")
    archive = scratch / "release.tar"
    subprocess.run(["git", "-C", git, "archive", "HEAD", "-o", archive], check=True)
    source = scratch / "files"
    source.mkdir()
    subprocess.run(["tar", "-xf", archive, "-C", source], check=True)
    # Codex follows local source paths. No link in the release may expose files outside it.
    for path in source.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(source):
            raise ValueError(f"release symlink points outside its tree: {path.relative_to(source)}")
    destination = releases / revision
    if destination.exists():
        check_files(source, destination)
        if {p.relative_to(source) for p in source.rglob("*")} != {p.relative_to(destination) for p in destination.rglob("*")}:
            raise ValueError(f"unexpected entries in the release snapshot {destination}")
    else:
        source.rename(destination)
    return revision, destination


def update_runner(checkout, repository, revision):
    checkout = checkout.resolve()
    with lock_directory(checkout):
        if (output("git", "-C", checkout, "branch", "--show-current") != "main"
                or output("git", "-C", checkout, "status", "--porcelain")
                or output("git", "-C", checkout, "remote", "get-url", "origin") != repository):
            raise ValueError(f"scheduled checkout must be clean main tracking {repository}: {checkout}")
        if output("git", "-C", checkout, "rev-parse", "HEAD") == revision:
            return
        # A runner started on an older release does not hold the shared directory lock.
        runner = checkout / "scripts/researcher-cron.sh"
        for process in Path("/proc").glob("[0-9]*"):
            try:
                arguments = (process / "cmdline").read_bytes().split(b"\x00")[:3]
                if any(arg.endswith(b"researcher-cron.sh")
                       and (process / "cwd" / os.fsdecode(arg)).resolve() == runner for arg in arguments):
                    raise ValueError(f"this checkout has an active runner (PID {process.name}); retry after it exits")
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue
        subprocess.run(["git", "-C", checkout, "fetch", "origin", "main"], check=True)
        if output("git", "-C", checkout, "rev-parse", "FETCH_HEAD") != revision:
            raise ValueError("published main changed during the update; retry")
        subprocess.run(["git", "-C", checkout, "merge-base", "--is-ancestor", "HEAD", revision], check=True)
        subprocess.run(["git", "-C", checkout, "merge", "--ff-only", revision], check=True)
        print(f"Scheduled Researcher updated at {checkout}")


def install(root, data, launcher):
    keys = ("CLAUDE_BIN", "CODEX_BIN", "CLAUDE_MARKETPLACE", "CODEX_MARKETPLACE", "HOST_ALIASES", "RUNNER_DIR")
    claude, codex, claude_market, codex_market, aliases, checkout = output(
        root / "scripts/config.sh", *["RESEARCHER_" + key for key in keys]).splitlines()
    name = read_json(root / ".claude-plugin/plugin.json")["name"]
    claude_id, codex_id = f"{name}@{claude_market}", f"{name}@{codex_market}"
    registered = json.loads(output(claude, "plugin", "marketplace", "list", "--json"))
    catalogue = Path(selected(registered, "name", claude_market)["installLocation"])
    source = selected(read_json(catalogue / ".claude-plugin/marketplace.json")["plugins"], "name", name)["source"]
    if not isinstance(source, dict) or source.get("source") != "url" or set(source) != {"source", "url"}:
        raise ValueError(f"expected a Git default-branch source for {claude_id}")
    repository = source["url"]
    codex_markets = json.loads(output(codex, "plugin", "marketplace", "list", "--json"))["marketplaces"]
    codex_catalogue = Path(selected(codex_markets, "name", codex_market)["root"]).resolve()
    entry = selected(read_json(codex_catalogue / ".agents/plugins/marketplace.json")["plugins"], "name", name)
    link = codex_catalogue / entry["source"]["path"]
    if entry["source"]["source"] != "local" or not link.is_symlink() or not link.parent.resolve().is_relative_to(codex_catalogue):
        raise ValueError(f"expected a local marketplace source symlink for {codex_id}")
    entry_point = link / "scripts/update_plugins.py"
    if ((launcher.exists() or launcher.is_symlink())
            and (not launcher.is_symlink() or launcher.readlink() != entry_point)):
        raise ValueError(f"another command already owns {launcher}")

    def claude_installs():
        return [r for r in json.loads(output(claude, "plugin", "list", "--json")) if r["id"] == claude_id]

    installs = claude_installs()
    if any(r["scope"] not in {"local", "project", "user"} for r in installs):
        raise ValueError(f"{claude_id} has an administrator-managed installation")

    data.mkdir(parents=True, exist_ok=True)
    with lock_directory(data), tempfile.TemporaryDirectory(dir=data) as temp:
        revision, release = stage_release(repository, data, Path(temp))
        print(f"Installing {name} from {repository} at {revision}", flush=True)
        if dict(pair.split("=", 1) for pair in aliases.split()).get(socket.gethostname().split(".")[0]) == "desktop":
            update_runner(Path(checkout), repository, revision)

        for row in installs or [{"scope": "user"}]:
            action = "update" if installs else "install"
            subprocess.run([claude, "plugin", action, "--scope", row["scope"], claude_id],
                           cwd=row.get("projectPath"), check=True)
        updated = claude_installs()
        expected = {(r["scope"], r.get("projectPath")) for r in installs} or {("user", None)}
        if {(r["scope"], r.get("projectPath")) for r in updated} != expected:
            raise ValueError("Claude's registered Researcher scopes changed during installation")
        for row in updated:
            check_files(release, Path(row["installPath"]))
            print(f"Claude {row['scope']} verified at {row['installPath']}")

        point_link(link, release)
        subprocess.run([codex, "plugin", "add", codex_id], check=True)
        codex_rows = json.loads(output(codex, "plugin", "list", "--marketplace", codex_market, "--json"))["installed"]
        current = selected(codex_rows, "pluginId", codex_id)
        version = read_json(release / ".codex-plugin/plugin.json")["version"]
        if current["version"] != version or not current["enabled"]:
            raise ValueError(f"{codex_id} has not activated version {version}")
        codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        cache = codex_home / "plugins/cache" / codex_market / name / version
        check_files(release, cache)
        print(f"Codex verified at {cache}")
        point_link(launcher, entry_point)
        print(f"New sessions can load this release. Next update: {launcher}")


if __name__ == "__main__":
    try:
        root = Path(__file__).resolve().parents[1]
        data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "researcher/releases"
        install(root, data, Path.home() / ".local/bin/researcher-update")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Researcher update failed: {exc}")
