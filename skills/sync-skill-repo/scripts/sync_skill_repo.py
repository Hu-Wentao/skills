#!/usr/bin/env python3
"""Register shared skill repositories and publish shared skill changes."""

from __future__ import annotations

import argparse
import filecmp
import json
import os
import re
import shutil
import socket
from datetime import datetime, timezone
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


SCHEMA = "sync-skill-repo.sources.v1"
EXCLUDED_DIRS = {
    ".git",
    ".ruff_cache",
    "__pycache__",
    "dist",
    "node_modules",
}
EXCLUDED_FILES = {".DS_Store", ".env"}


class SyncError(RuntimeError):
    """Raised for expected preflight and configuration failures."""


@dataclass(frozen=True)
class Target:
    repo: Path
    destination: Path
    destination_relative: Path
    source_id: str | None
    lock_path: Path | None


@dataclass(frozen=True)
class ProjectSkillInput:
    project_root: Path
    lock_path: Path
    lock_entry: dict[str, object] | None

    @property
    def is_private_source(self) -> bool:
        return self.lock_entry is None


@dataclass(frozen=True)
class InstallationScope:
    name: str
    project_root: Path
    lock_path: Path
    expected_skill: Path
    context_project_root: Path | None


@dataclass(frozen=True)
class SourceContext:
    repo: Path
    skill_dir: Path
    skill_relative: Path
    branch: str
    upstream: str
    upstream_remote: str
    upstream_branch: str
    upstream_push_url: str


@dataclass(frozen=True)
class UpdateTarget:
    scope: str
    lock_path: Path
    installed_skill: Path


@dataclass(frozen=True)
class PublishReceipt:
    source: SourceContext
    update_root: Path | None
    update_targets: tuple[UpdateTarget, ...]
    push_enabled: bool
    reinstall_enabled: bool


def default_registry_path() -> Path:
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    return codex_home.expanduser() / "skill-source-repositories.json"


def run_git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SyncError(f"git {' '.join(args)} failed in {repo}: {detail}")
    return result.stdout.strip()


def normalize_source(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise SyncError("Source identifier cannot be empty")

    if value.startswith("git@") and ":" in value:
        host, path = value[4:].split(":", 1)
        value = f"{host}/{path}"
    elif "://" in value:
        parsed = urlparse(value)
        if not parsed.hostname:
            raise SyncError(f"Invalid source URL: {raw}")
        value = f"{parsed.hostname}/{parsed.path.lstrip('/')}"
    elif value.count("/") == 1:
        value = f"github.com/{value}"

    value = value.rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    parts = value.split("/")
    if len(parts) < 3 or not all(parts[:3]):
        raise SyncError(f"Invalid source identifier: {raw}")
    return value.lower()


def _matches_host(remote_url: str, host: str) -> bool:
    expected = host.lower().strip().rstrip("/")
    if not expected:
        raise SyncError("Host allowlist entry cannot be empty")
    return normalize_source(remote_url).startswith(f"{expected}/")


def empty_registry() -> dict[str, object]:
    return {"schema": SCHEMA, "repositories": []}


def load_registry(path: Path, *, allow_missing: bool = False) -> dict[str, object]:
    if not path.is_file():
        if allow_missing:
            return empty_registry()
        raise SyncError(
            f"Source registry not found: {path}. Register the source repository first."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"Cannot read source registry {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise SyncError(f"Registry must use schema {SCHEMA}: {path}")
    repositories = data.get("repositories")
    if not isinstance(repositories, list):
        raise SyncError(f"Registry repositories must be a list: {path}")
    for entry in repositories:
        if not isinstance(entry, dict):
            raise SyncError(f"Invalid repository entry in {path}")
        if set(entry) != {"source", "path", "aliases"}:
            raise SyncError(
                f"Repository entries require source, path, and aliases: {path}"
            )
        if not isinstance(entry["path"], str) or not isinstance(entry["aliases"], list):
            raise SyncError(f"Invalid repository path or aliases in {path}")
        normalize_source(str(entry["source"]))
        for alias in entry["aliases"]:
            if not isinstance(alias, str):
                raise SyncError(f"Repository aliases must be strings: {path}")
            normalize_source(alias)
    return data


def save_registry(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        handle.write(payload)
        temporary = Path(handle.name)
    temporary.replace(path)


def git_root(path: Path) -> Path:
    root = run_git(path, "rev-parse", "--show-toplevel")
    return Path(root).resolve()


def register_repository(
    repo_input: Path,
    registry_path: Path,
    source_override: str | None,
    aliases: list[str],
) -> dict[str, object]:
    repo = repo_input.expanduser().resolve()
    if not repo.is_dir() or git_root(repo) != repo:
        raise SyncError(f"Repository path must be a Git worktree root: {repo}")

    origin = run_git(repo, "remote", "get-url", "origin", check=False)
    if not source_override and not origin:
        raise SyncError("Repository has no origin; pass --source <id>")
    source = normalize_source(source_override or origin)
    normalized_aliases = {normalize_source(alias) for alias in aliases}
    normalized_aliases.discard(source)

    data = load_registry(registry_path, allow_missing=True)
    repositories = data["repositories"]
    assert isinstance(repositories, list)
    match: dict[str, object] | None = None
    for entry in repositories:
        assert isinstance(entry, dict)
        known = {normalize_source(str(entry["source"]))}
        known.update(normalize_source(str(alias)) for alias in entry["aliases"])
        if Path(str(entry["path"])).expanduser().resolve() == repo or source in known:
            if match is not None and match is not entry:
                raise SyncError(f"Registry contains conflicting entries for {source}")
            match = entry

    if match is not None:
        normalized_aliases.add(normalize_source(str(match["source"])))
        normalized_aliases.update(
            normalize_source(str(alias)) for alias in match["aliases"]
        )
        normalized_aliases.discard(source)
    replacement = {
        "source": source,
        "path": str(repo),
        "aliases": sorted(normalized_aliases),
    }
    if match is None:
        repositories.append(replacement)
    else:
        match.clear()
        match.update(replacement)
    repositories.sort(key=lambda item: str(item["source"]))
    save_registry(registry_path, data)
    return replacement


def resolve_registered_repo(registry: dict[str, object], source: str) -> Path:
    wanted = normalize_source(source)
    matches: list[Path] = []
    repositories = registry["repositories"]
    assert isinstance(repositories, list)
    for entry in repositories:
        assert isinstance(entry, dict)
        identifiers = {normalize_source(str(entry["source"]))}
        identifiers.update(normalize_source(str(alias)) for alias in entry["aliases"])
        if wanted in identifiers:
            matches.append(Path(str(entry["path"])).expanduser().resolve())
    if not matches:
        raise SyncError(f"No local source repository is registered for {source}")
    if len(set(matches)) != 1:
        raise SyncError(f"Multiple local source repositories match {source}")
    repo = matches[0]
    if not repo.is_dir() or git_root(repo) != repo:
        raise SyncError(f"Registered path is not a Git worktree root: {repo}")
    return repo


def read_skill_name(skill_dir: Path) -> str:
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.is_file():
        raise SyncError(f"Missing {skill_file}")
    text = skill_file.read_text(encoding="utf-8")
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    if not match:
        raise SyncError(f"Invalid YAML frontmatter in {skill_file}")
    name_match = re.search(r"(?m)^name:\s*([^\s#]+)\s*$", match.group(1))
    if not name_match:
        raise SyncError(f"Missing frontmatter name in {skill_file}")
    name = name_match.group(1).strip("'\"")
    if name != skill_dir.name:
        raise SyncError(
            f"SKILL.md name '{name}' does not match folder '{skill_dir.name}'"
        )
    if not re.fullmatch(r"[a-z0-9-]+", name):
        raise SyncError(f"Invalid skill name: {name}")
    return name


def nearest_lock(skill_dir: Path, project_root: Path) -> Path | None:
    current = skill_dir.resolve()
    project_root = project_root.resolve()
    while True:
        candidate = current / "skills-lock.json"
        if _usable_lock_file(candidate):
            return candidate
        if current == project_root:
            return None
        if project_root not in current.parents:
            return None
        current = current.parent


def _has_git_metadata_component(path: Path) -> bool:
    return any(part.casefold() == ".git" for part in path.parts)


def contained_path(repo: Path, relative: Path) -> tuple[Path, Path]:
    if relative.is_absolute():
        raise SyncError(f"Destination must be relative to its repository: {relative}")
    if _has_git_metadata_component(relative):
        raise SyncError(f"Invalid destination inside repository: {relative}")
    destination = (repo / relative).resolve()
    try:
        normalized = destination.relative_to(repo)
    except ValueError as exc:
        raise SyncError(f"Destination escapes its repository: {relative}") from exc
    if not normalized.parts or _has_git_metadata_component(normalized):
        raise SyncError(f"Invalid destination inside repository: {relative}")
    return destination, normalized


def resolve_target(
    skill_dir: Path,
    skill_name: str,
    registry_path: Path,
    repo_override: Path | None,
    destination_override: Path | None,
) -> Target:
    logical_skill = _absolute_path(skill_dir)
    project_input = _project_skill_input(logical_skill, skill_name)
    if project_input is not None and project_input.is_private_source:
        _raise_project_private_source(project_input.project_root, skill_name)
    if project_input is not None:
        if repo_override is not None or destination_override is not None:
            raise SyncError(
                f"A matching project lock owns {skill_name}; --repo and "
                "--destination cannot override it"
            )
        lock_path = project_input.lock_path
        assert project_input.lock_entry is not None
        entry = project_input.lock_entry
    else:
        _reject_project_config_target(logical_skill, skill_name)
        if repo_override is not None:
            repo = repo_override.expanduser().resolve()
            if not repo.is_dir() or git_root(repo) != repo:
                raise SyncError(
                    f"Destination repository must be a Git worktree root: {repo}"
                )
            relative = destination_override or Path("skills") / skill_name
            destination, normalized = contained_path(repo, relative)
            return Target(repo, destination, normalized, None, None)

        if destination_override is not None:
            raise SyncError(
                "--destination requires --repo when no lock-derived repository is used"
            )

        project_root = git_root(skill_dir)
        lock_path = nearest_lock(skill_dir, project_root)
        if lock_path is None:
            raise SyncError(
                "No skills-lock.json found; pass --repo and optional --destination"
            )
        try:
            entry = _cli_lock_skills(lock_path, "project")[skill_name]
        except KeyError as exc:
            raise SyncError(
                f"No usable lock entry for {skill_name}; pass --repo and optional --destination"
            ) from exc
        if not isinstance(entry, dict):
            raise SyncError(f"No usable lock entry for {skill_name}: {lock_path}")

    try:
        source_id = str(entry["source"])
    except KeyError as exc:
        raise SyncError(f"No usable lock entry for {skill_name}: {lock_path}") from exc
    locked_skill_file = _validated_project_lock_skill_path(
        entry, skill_name, lock_path
    )
    relative = (
        locked_skill_file.parent
        if locked_skill_file is not None
        else Path("skills") / skill_name
    )

    registry = load_registry(registry_path)
    repo = resolve_registered_repo(registry, source_id)
    destination, normalized = contained_path(repo, relative)
    return Target(repo, destination, normalized, source_id, lock_path)


def _source_context_in_repo(
    repo: Path,
    skill_dir: Path,
    *,
    require_tracked: bool,
    allowed_host: str = "github.com",
) -> SourceContext:
    repository = repo.expanduser().resolve()
    skill = skill_dir.expanduser().resolve()
    try:
        relative = skill.relative_to(repository)
    except ValueError as exc:
        raise SyncError(f"Skill is outside its source repository: {skill}") from exc
    tracked = run_git(
        repository,
        "ls-files",
        "--error-unmatch",
        str(relative / "SKILL.md"),
        check=False,
    )
    if require_tracked and not tracked:
        raise SyncError(f"Skill is not tracked in its source repository: {skill}")
    origin = run_git(repository, "remote", "get-url", "origin", check=False)
    if not origin or not _matches_host(origin, allowed_host):
        raise SyncError(
            f"Skill source repository has no {allowed_host} origin: {repository}"
        )
    branch = run_git(repository, "branch", "--show-current")
    if not branch:
        raise SyncError(
            f"Source repository is in detached HEAD state: {repository}"
        )
    upstream = run_git(
        repository,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
        check=False,
    )
    if not upstream:
        raise SyncError(f"Current branch '{branch}' has no configured upstream")
    upstream_remote = run_git(
        repository, "config", f"branch.{branch}.remote", check=False
    )
    merge_ref = run_git(
        repository, "config", f"branch.{branch}.merge", check=False
    )
    if (
        not upstream_remote
        or upstream_remote == "."
        or not merge_ref.startswith("refs/heads/")
    ):
        raise SyncError(
            f"Current branch '{branch}' has no pushable remote branch upstream"
        )
    upstream_push_url = run_git(
        repository,
        "remote",
        "get-url",
        "--push",
        upstream_remote,
        check=False,
    )
    if not upstream_push_url or not _matches_host(upstream_push_url, allowed_host):
        raise SyncError(
            f"Configured upstream remote is not {allowed_host}: {upstream_remote}"
        )
    upstream_branch = merge_ref.removeprefix("refs/heads/")
    expected_upstream = f"{upstream_remote}/{upstream_branch}"
    if upstream != expected_upstream:
        raise SyncError(
            f"Resolved upstream {upstream} does not match branch configuration "
            f"{expected_upstream}"
        )
    return SourceContext(
        repository,
        skill,
        relative,
        branch,
        upstream,
        upstream_remote,
        upstream_branch,
        upstream_push_url,
    )


def _source_context(skill_dir: Path) -> SourceContext:
    skill = skill_dir.expanduser().resolve()
    return _source_context_in_repo(
        git_root(skill), skill, require_tracked=True
    )


def _direct_source_context(skill_dir: Path) -> SourceContext | None:
    skill = skill_dir.expanduser().resolve()
    try:
        repo = git_root(skill)
        relative = skill.relative_to(repo)
    except (SyncError, ValueError):
        return None
    tracked = run_git(
        repo,
        "ls-files",
        "--error-unmatch",
        str(relative / "SKILL.md"),
        check=False,
    )
    origin = run_git(repo, "remote", "get-url", "origin", check=False)
    if (
        not tracked
        or not origin
        or not normalize_source(origin).startswith("github.com/")
    ):
        return None
    return _source_context_in_repo(repo, skill, require_tracked=True)


def _git_changed_paths(repo: Path) -> set[Path]:
    commands = (
        ("diff", "--name-only"),
        ("diff", "--cached", "--name-only"),
        ("ls-files", "--others", "--exclude-standard"),
    )
    changed: set[Path] = set()
    for command in commands:
        output = run_git(repo, *command)
        changed.update(Path(line) for line in output.splitlines() if line)
    return changed


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _refresh_source_upstream(context: SourceContext) -> None:
    run_git(
        context.repo,
        "fetch",
        "--quiet",
        context.upstream_push_url,
        f"+refs/heads/{context.upstream_branch}:"
        f"refs/remotes/{context.upstream_remote}/{context.upstream_branch}",
    )


def _source_ahead(context: SourceContext) -> int:
    return int(
        run_git(
            context.repo,
            "rev-list",
            "--count",
            f"{context.upstream}..HEAD",
        )
    )


def _source_behind(context: SourceContext) -> int:
    return int(
        run_git(
            context.repo,
            "rev-list",
            "--count",
            f"HEAD..{context.upstream}",
        )
    )


def _check_source_repo(
    context: SourceContext,
    *,
    allow_dirty: bool,
    allow_skill_changes: bool,
    expected_upstream_head: str | None = None,
    expected_source_head: str | None = None,
) -> None:
    unmerged = run_git(
        context.repo, "diff", "--name-only", "--diff-filter=U"
    )
    if unmerged:
        raise SyncError(
            "Source repository has unresolved merge conflicts; publishing must "
            f"not stage them:\n{unmerged}"
        )
    changed = _git_changed_paths(context.repo)
    outside = sorted(
        path for path in changed if not _inside(path, context.skill_relative)
    )
    if outside and not allow_dirty:
        rendered = "\n".join(str(path) for path in outside)
        raise SyncError(
            "Source repository has unrelated changes; choose 先提交 or 先忽略. "
            f"Use --allow-dirty only for 先忽略:\n{rendered}"
        )
    skill_changes = sorted(
        path for path in changed if _inside(path, context.skill_relative)
    )
    if skill_changes and not allow_skill_changes:
        rendered = "\n".join(str(path) for path in skill_changes)
        raise SyncError(
            "--no-push cannot reinstall unpublished source changes:\n"
            f"{rendered}"
        )
    behind = _source_behind(context)
    if behind:
        raise SyncError(
            f"Source branch is behind or diverged from {context.upstream} by "
            f"{behind} commit(s); reconcile it before publishing"
        )
    ahead = _source_ahead(context)
    if ahead:
        upstream_head = run_git(context.repo, "rev-parse", context.upstream)
        source_head = run_git(context.repo, "rev-parse", "HEAD")
        if (
            expected_upstream_head != upstream_head
            or expected_source_head != source_head
        ):
            raise SyncError(
                f"Source repository has {ahead} existing ahead commit(s); "
                "authorize only the exact range with --expected-upstream-head "
                "and --expected-source-head"
            )


def _commit_skill(context: SourceContext, message: str) -> str | None:
    run_git(context.repo, "add", "--", str(context.skill_relative))
    staged = run_git(
        context.repo,
        "diff",
        "--cached",
        "--name-only",
        "--",
        str(context.skill_relative),
    )
    if not staged:
        return None
    run_git(
        context.repo,
        "commit",
        "-m",
        message,
        "--",
        str(context.skill_relative),
    )
    return run_git(context.repo, "rev-parse", "HEAD")


def excluded(relative: Path) -> bool:
    return (
        _has_git_metadata_component(relative)
        or any(part in EXCLUDED_DIRS for part in relative.parts)
        or relative.name in EXCLUDED_FILES
        or relative.suffix == ".pyc"
        or relative.name.startswith(".env.")
    )


def source_entries(skill_dir: Path) -> dict[Path, Path]:
    entries: dict[Path, Path] = {}
    for path in skill_dir.rglob("*"):
        relative = path.relative_to(skill_dir)
        if excluded(relative):
            continue
        if path.is_symlink():
            target = (path.parent / os.readlink(path)).resolve()
            try:
                target.relative_to(skill_dir)
            except ValueError as exc:
                raise SyncError(f"Symlink escapes source skill: {path}") from exc
        entries[relative] = path
    return entries


def same_entry(source: Path, destination: Path) -> bool:
    if source.is_symlink():
        return destination.is_symlink() and os.readlink(source) == os.readlink(
            destination
        )
    if source.is_dir():
        return destination.is_dir() and not destination.is_symlink()
    if not destination.is_file() or destination.is_symlink():
        return False
    same_content = filecmp.cmp(source, destination, shallow=False)
    same_mode = (source.stat().st_mode & 0o111) == (destination.stat().st_mode & 0o111)
    return same_content and same_mode


def copy_plan(
    skill_dir: Path, destination: Path
) -> tuple[list[tuple[str, Path]], list[Path]]:
    source = source_entries(skill_dir)
    changes: list[tuple[str, Path]] = []
    for relative, path in source.items():
        target = destination / relative
        if not target.exists() and not target.is_symlink():
            changes.append(("ADD", relative))
        elif not same_entry(path, target):
            changes.append(("UPDATE", relative))

    preserved: list[Path] = []
    if destination.is_dir():
        for path in destination.rglob("*"):
            relative = path.relative_to(destination)
            if not excluded(relative) and relative not in source:
                preserved.append(relative)
    return sorted(changes), sorted(preserved)


def installed_content_changes(
    source_skill: Path, installed_skill: Path
) -> list[tuple[str, Path]]:
    """Compare installed content while allowing installer-normalized file modes."""

    source = source_entries(source_skill)
    changes: list[tuple[str, Path]] = []
    for relative, source_path in source.items():
        installed = installed_skill / relative
        if not installed.exists() and not installed.is_symlink():
            changes.append(("ADD", relative))
        elif source_path.is_symlink():
            if not installed.is_symlink() or os.readlink(
                source_path
            ) != os.readlink(installed):
                changes.append(("UPDATE", relative))
        elif source_path.is_dir():
            if not installed.is_dir() or installed.is_symlink():
                changes.append(("UPDATE", relative))
        elif (
            not installed.is_file()
            or installed.is_symlink()
            or not filecmp.cmp(source_path, installed, shallow=False)
        ):
            changes.append(("UPDATE", relative))
    if installed_skill.is_dir():
        for installed_path in installed_skill.rglob("*"):
            relative = installed_path.relative_to(installed_skill)
            if not excluded(relative) and relative not in source:
                changes.append(("REMOVE", relative))
    return sorted(changes)


def replace_entry(source: Path, destination: Path) -> None:
    if source.is_dir() and not source.is_symlink():
        if destination.is_symlink() or (
            destination.exists() and not destination.is_dir()
        ):
            destination.unlink()
        destination.mkdir(parents=True, exist_ok=True)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        if destination.is_dir() and not destination.is_symlink():
            shutil.rmtree(destination)
        else:
            destination.unlink()
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    else:
        shutil.copy2(source, destination)


def apply_copy(skill_dir: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for relative, source in sorted(source_entries(skill_dir).items()):
        replace_entry(source, destination / relative)


def find_validator() -> Path:
    skills_root = Path(__file__).resolve().parents[2]
    candidates = [
        skills_root / "skillcraft" / "scripts" / "quick_validate.mjs",
        Path.home() / ".agents" / "skills" / "skillcraft" / "scripts" / "quick_validate.mjs",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SyncError("Cannot find skillcraft/scripts/quick_validate.mjs")


def validate_skill(destination: Path) -> None:
    node = shutil.which("node")
    if node is None:
        raise SyncError("node is required for skillcraft validation")
    result = subprocess.run(
        [node, str(find_validator()), str(destination)],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SyncError(f"skillcraft validation failed for {destination}: {detail}")


def run_skill_tests(skill_dir: Path) -> str:
    runner = skill_dir / "scripts" / "tests" / "run.py"
    if not runner.is_file():
        return "not_present"
    result = subprocess.run(
        ["uv", "run", "--script", str(runner)],
        cwd=skill_dir,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SyncError(f"skill tests failed for {skill_dir}: {detail}")
    return "passed"


def push_with_retry(repo: Path, attempts: int, retry_delay: float) -> None:
    command = ["git", "-C", str(repo), "push"]
    failures: list[str] = []
    for attempt in range(1, attempts + 1):
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
        )
        output = "\n".join(
            part.strip() for part in (result.stdout, result.stderr) if part.strip()
        )
        if result.returncode == 0:
            if output:
                print(output)
            print(f"Pushed on attempt {attempt}/{attempts}.")
            return
        failures.append(
            f"attempt {attempt}/{attempts}, exit {result.returncode}:\n"
            f"{output or '<no git output>'}"
        )
        if attempt < attempts and retry_delay:
            time.sleep(retry_delay)
    rendered = "\n\n".join(failures)
    raise SyncError(
        f"git push failed after {attempts} attempts. "
        f"Command: {' '.join(command)}\n{rendered}"
    )


def push_source_with_retry(
    context: SourceContext, attempts: int, retry_delay: float
) -> None:
    remote_ref = f"refs/heads/{context.upstream_branch}"
    command = [
        "git",
        "-C",
        str(context.repo),
        "push",
        context.upstream_push_url,
        f"HEAD:{remote_ref}",
    ]
    failures: list[str] = []
    for attempt in range(1, attempts + 1):
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
        )
        output = "\n".join(
            part.strip()
            for part in (result.stdout, result.stderr)
            if part.strip()
        )
        if result.returncode == 0:
            if output:
                print(output)
            print(f"Pushed on attempt {attempt}/{attempts}.")
            break
        failures.append(
            f"attempt {attempt}/{attempts}, exit {result.returncode}:\n"
            f"{output or '<no git output>'}"
        )
        if attempt < attempts and retry_delay:
            time.sleep(retry_delay)
    else:
        rendered = "\n\n".join(failures)
        raise SyncError(
            f"git push failed after {attempts} attempts. "
            f"Command: {' '.join(command)}\n{rendered}"
        )

    local_head = run_git(context.repo, "rev-parse", "HEAD")
    remote_output = run_git(
        context.repo,
        "ls-remote",
        "--heads",
        context.upstream_push_url,
        remote_ref,
    )
    remote_head = remote_output.split(maxsplit=1)[0] if remote_output else ""
    if remote_head != local_head:
        raise SyncError(
            f"Push returned success but {context.upstream_push_url} "
            f"{context.upstream_branch} "
            f"is {remote_head or '<missing>'}, expected {local_head}"
        )
    run_git(
        context.repo,
        "update-ref",
        f"refs/remotes/{context.upstream_remote}/{context.upstream_branch}",
        local_head,
    )


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def _non_negative_float(value: str) -> float:
    parsed = float(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def _compute_skill_folder_hash(skill_dir: Path) -> str:
    node = shutil.which("node")
    if node is None:
        raise SyncError("node is required to verify the Skills CLI folder hash")
    script = r"""
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const root = process.argv[1];
const files = [];
function collect(current) {
  for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
    const full = path.join(current, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === ".git" || entry.name === "node_modules") continue;
      collect(full);
    } else if (entry.isFile()) {
      files.push({
        relativePath: path.relative(root, full).split("\\").join("/"),
        content: fs.readFileSync(full),
      });
    }
  }
}
collect(root);
files.sort((left, right) => left.relativePath.localeCompare(right.relativePath));
const hash = crypto.createHash("sha256");
for (const file of files) {
  hash.update(file.relativePath);
  hash.update(file.content);
}
process.stdout.write(hash.digest("hex"));
"""
    result = subprocess.run(
        [node, "-e", script, str(skill_dir.resolve())],
        check=False,
        capture_output=True,
        text=True,
    )
    value = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{64}", value):
        detail = result.stderr.strip() or result.stdout.strip() or "<no output>"
        raise SyncError(f"Cannot compute Skills CLI folder hash: {detail}")
    return value


def _verified_lock_hash(
    lock_path: Path,
    skill_name: str,
    installed_skill: Path | None = None,
    expected_git_tree_hash: str | None = None,
) -> str:
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        entry = lock["skills"][skill_name]
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise SyncError(
            f"Refresh succeeded but {lock_path} has no usable {skill_name} hash"
        ) from exc
    if not isinstance(entry, dict):
        raise SyncError(
            f"Refresh succeeded but {lock_path} has no usable {skill_name} hash"
        )
    for field, lengths in (
        ("computedHash", (64,)),
        ("skillFolderHash", (40, 64)),
    ):
        value = entry.get(field)
        if value is None:
            continue
        if isinstance(value, str) and any(
            re.fullmatch(rf"[0-9a-f]{{{length}}}", value)
            for length in lengths
        ):
            if installed_skill is not None and len(value) == 64:
                actual = _compute_skill_folder_hash(installed_skill)
                if value != actual:
                    raise SyncError(
                        f"Refresh succeeded but {lock_path} records stale "
                        f"{skill_name} {field}: {value}, expected {actual}"
                    )
            if len(value) == 40 and expected_git_tree_hash is not None:
                if value != expected_git_tree_hash:
                    raise SyncError(
                        f"Refresh succeeded but {lock_path} records stale "
                        f"{skill_name} {field}: {value}, expected "
                        f"{expected_git_tree_hash}"
                    )
            return value
        raise SyncError(
            f"Refresh succeeded but {lock_path} has an invalid "
            f"{skill_name} {field}"
        )
    raise SyncError(
        f"Refresh succeeded but {lock_path} has no usable {skill_name} hash"
    )


def _run_installer_with_retry(
    command: list[str],
    *,
    cwd: Path,
    attempts: int,
    retry_delay: float,
    action: str,
) -> None:
    failures: list[str] = []
    for attempt in range(1, attempts + 1):
        result = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
        output = "\n".join(
            part.strip() for part in (result.stdout, result.stderr) if part.strip()
        )
        if result.returncode == 0:
            if output:
                print(output)
            print(f"{action} on attempt {attempt}/{attempts}.")
            return
        rendered_output = output or "<no installer output>"
        failures.append(
            f"attempt {attempt}/{attempts}, exit {result.returncode}:\n"
            f"{rendered_output}"
        )
        normalized_output = rendered_output.lower()
        if any(
            marker in normalized_output
            for marker in (
                "eperm",
                "eacces",
                "operation not permitted",
                "permission denied",
            )
        ):
            raise SyncError(
                f"{action} failed with a non-retryable filesystem permission "
                f"error. Command: {' '.join(command)}\n{failures[-1]}\n"
                "Run the exact command in a terminal that can write the target "
                "skill directory."
            )
        if attempt < attempts and retry_delay:
            time.sleep(retry_delay)
    rendered = "\n\n".join(failures)
    raise SyncError(
        f"{action} failed after {attempts} attempts. "
        f"Command: {' '.join(command)}\n{rendered}"
    )


def _verify_installed_skill(
    source_skill: Path,
    installed_skill: Path,
    lock_path: Path | None,
    expected_git_tree_hash: str | None = None,
) -> None:
    skill_name = read_skill_name(source_skill)
    if read_skill_name(installed_skill) != skill_name:
        raise SyncError("Installed and source skill names do not match")
    changes = installed_content_changes(source_skill, installed_skill)
    if changes:
        detail = ", ".join(f"{action} {path}" for action, path in changes)
        raise SyncError(
            f"Installed {skill_name} differs from source after installer success: "
            f"{detail}"
        )
    print(f"Verified installed skill matches source: {source_skill}")
    if lock_path is not None:
        computed_hash = _verified_lock_hash(
            lock_path,
            skill_name,
            installed_skill,
            expected_git_tree_hash,
        )
        print(f"Verified lock hash: {computed_hash} ({lock_path})")


def _resolve_private_install_roots(
    args: argparse.Namespace, private_host: str | None, repo: Path
) -> list[Path]:
    """Resolve private-host install roots with fail-closed shape checks."""

    if not args.install_root:
        return []
    if not private_host:
        raise SyncError("--install-root requires --private-host")
    roots: list[Path] = []
    for raw in args.install_root:
        root = _absolute_path(Path(raw).expanduser())
        if root.name != "skills" or root.parent.name != ".agents":
            raise SyncError(
                f"--install-root must be a <project>/.agents/skills directory: {root}"
            )
        if not root.is_dir():
            raise SyncError(f"--install-root directory does not exist: {root}")
        if _inside(root, repo):
            raise SyncError(
                f"--install-root must stay outside the source repository: {root}"
            )
        if root not in roots:
            roots.append(root)
    return roots


def _sync_private_install(context: SourceContext, install_root: Path) -> str:
    """Mirror one published skill into an install root and verify it exactly."""

    installed = install_root / context.skill_dir.name
    source = context.skill_dir
    if installed.exists() or installed.is_symlink():
        if installed.is_symlink() or not installed.is_dir():
            raise SyncError(
                f"Private install target is not a manageable directory: {installed}"
            )
        shutil.rmtree(installed)
    apply_copy(source, installed)
    changes = installed_content_changes(source, installed)
    if changes:
        detail = ", ".join(f"{action} {path}" for action, path in changes)
        raise SyncError(
            f"Private install for {installed.name} differs after copy: {detail}"
        )
    print(f"Verified private install matches source: {installed}")
    return "verified"


def _apply_private_install_roots(
    receipt: dict[str, object],
    install_roots: list[Path],
    contexts: list[SourceContext],
    skill_receipts: list[dict[str, object]],
) -> None:
    """Sync and verify every private install root, preserving partial receipts."""

    if not install_roots:
        for item in skill_receipts:
            item["update"] = "not_managed_private"
        return
    install_receipts: list[dict[str, object]] = []
    for root in install_roots:
        root_receipt: dict[str, object] = {"root": str(root), "skills": {}}
        for context, item in zip(contexts, skill_receipts):
            item["update"] = "pending"
            try:
                root_receipt["skills"][context.skill_dir.name] = (  # type: ignore[index]
                    _sync_private_install(context, root)
                )
            except SyncError:
                skills_map = root_receipt["skills"]
                assert isinstance(skills_map, dict)
                skills_map[context.skill_dir.name] = "failed"
                item["update"] = "failed"
                receipt["install_roots"] = install_receipts + [root_receipt]
                raise
            item["update"] = "verified"
        install_receipts.append(root_receipt)
    receipt["install_roots"] = install_receipts


def _shared_global_skills_root() -> Path:
    return Path.home() / ".agents" / "skills"


def _global_skill_lock_path(global_skills_root: Path | None = None) -> Path:
    xdg_state_home = os.environ.get("XDG_STATE_HOME")
    if xdg_state_home:
        return Path(xdg_state_home).expanduser() / "skills" / ".skill-lock.json"
    skills_root = global_skills_root or _shared_global_skills_root()
    return _absolute_path(skills_root).parent / ".skill-lock.json"


def _usable_lock_file(lock_path: Path) -> bool:
    if not os.path.lexists(lock_path):
        return False
    if lock_path.is_symlink() or not lock_path.is_file():
        raise SyncError(f"Skill lock is not a usable regular file: {lock_path}")
    return True


def _lock_skills(lock_path: Path) -> dict[str, object]:
    if not _usable_lock_file(lock_path):
        return {}
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        skills = data["skills"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        raise SyncError(f"Cannot inspect skill lock {lock_path}: {exc}") from exc
    if not isinstance(skills, dict):
        raise SyncError(f"Skill lock has no skills object: {lock_path}")
    return skills


def _lock_tracks_skill(lock_path: Path, skill_name: str) -> bool:
    return skill_name in _lock_skills(lock_path)


def _cli_lock_skills(lock_path: Path, scope: str) -> dict[str, object]:
    if not _usable_lock_file(lock_path):
        return {}
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    minimum_version = 1 if scope == "project" else 3
    version = data.get("version") if isinstance(data, dict) else None
    skills = data.get("skills") if isinstance(data, dict) else None
    if (
        isinstance(version, bool)
        or not isinstance(version, (int, float))
        or version < minimum_version
        or not isinstance(skills, dict)
    ):
        return {}
    return skills


def _validate_installation_source(
    lock_path: Path,
    skill_name: str,
    source: SourceContext,
) -> None:
    entry = _lock_skills(lock_path).get(skill_name)
    if not isinstance(entry, dict):
        raise SyncError(f"Lock has no usable {skill_name} entry: {lock_path}")
    raw_source = entry.get("source") or entry.get("sourceUrl")
    if not isinstance(raw_source, str) or not raw_source.strip():
        raise SyncError(
            f"Lock entry for {skill_name} has no source identity: {lock_path}"
        )
    locked_source = normalize_source(raw_source)
    push_source = normalize_source(source.upstream_push_url)
    if locked_source != push_source:
        raise SyncError(
            f"Installation source {locked_source} does not match actual push "
            f"endpoint {push_source}"
        )
    locked_skill_path = entry.get("skillPath")
    if not isinstance(locked_skill_path, str) or not locked_skill_path:
        raise SyncError(
            f"Skills CLI cannot update {skill_name} from {lock_path}: "
            "the lock entry has no skillPath"
        )
    expected_skill_path = (source.skill_relative / "SKILL.md").as_posix()
    if locked_skill_path != expected_skill_path:
        raise SyncError(
            f"Installation skillPath {locked_skill_path!r} does not match publish "
            f"skill path {expected_skill_path!r}"
        )


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(path.expanduser()))


def _same_location(left: Path, right: Path) -> bool:
    left_absolute = _absolute_path(left)
    right_absolute = _absolute_path(right)
    if left_absolute == right_absolute:
        return True
    return (
        left_absolute.name == right_absolute.name
        and left_absolute.parent.resolve() == right_absolute.parent.resolve()
    )


def _project_root_from_installed_path(
    installed_skill: Path,
    skill_name: str,
    *,
    require_name_match: bool = True,
) -> Path | None:
    if require_name_match and installed_skill.name != skill_name:
        return None
    skills_root = installed_skill.parent
    agents_root = skills_root.parent
    if skills_root.name != "skills" or agents_root.name != ".agents":
        return None
    return _absolute_path(agents_root.parent)


def _validated_project_lock_skill_path(
    entry: dict[str, object], skill_name: str, lock_path: Path
) -> Path | None:
    raw_skill_path = entry.get("skillPath")
    if raw_skill_path is None:
        return None
    relative = Path(raw_skill_path) if isinstance(raw_skill_path, str) else None
    if (
        relative is None
        or not raw_skill_path
        or "\x00" in raw_skill_path
        or relative.is_absolute()
        or relative.name != "SKILL.md"
        or relative.parent.name != skill_name
        or ".." in relative.parts
        or _has_git_metadata_component(relative)
    ):
        raise SyncError(
            f"Matching project lock entry for {skill_name} has a present invalid "
            f"skillPath; ownership is ambiguous: {lock_path}"
        )
    return relative


def _matching_project_lock_entry(
    lock_path: Path, skill_name: str
) -> dict[str, object] | None:
    try:
        usable_lock = _usable_lock_file(lock_path)
    except SyncError as exc:
        raise SyncError(
            f"Cannot determine ownership for {skill_name}; project lock is not "
            f"a usable regular file: {lock_path}"
        ) from exc
    if not usable_lock:
        return None
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(
            f"Cannot determine ownership for {skill_name}; project lock is "
            f"corrupt or ambiguous: {lock_path}: {exc}"
        ) from exc
    if not isinstance(data, dict) or "skills" not in data:
        raise SyncError(
            f"Cannot determine ownership for {skill_name}; project lock is "
            f"corrupt or ambiguous: {lock_path}"
        )
    skills = data["skills"]
    if not isinstance(skills, dict):
        raise SyncError(
            f"Cannot determine ownership for {skill_name}; project lock has an "
            f"invalid skills object: {lock_path}"
        )
    if skill_name not in skills:
        return None

    version = data.get("version")
    entry = skills[skill_name]
    if (
        isinstance(version, bool)
        or not isinstance(version, (int, float))
        or version < 1
        or not isinstance(entry, dict)
    ):
        raise SyncError(
            f"Matching project lock entry for {skill_name} is invalid or "
            f"incomplete; ownership is ambiguous: {lock_path}"
        )
    raw_source = entry.get("source")
    if not isinstance(raw_source, str) or not raw_source.strip():
        raise SyncError(
            f"Matching project lock entry for {skill_name} is invalid or "
            f"incomplete; source is missing: {lock_path}"
        )
    try:
        normalize_source(raw_source)
    except SyncError as exc:
        raise SyncError(
            f"Matching project lock entry for {skill_name} has an invalid "
            f"source; ownership is ambiguous: {lock_path}"
        ) from exc
    _validated_project_lock_skill_path(entry, skill_name, lock_path)
    return entry


def _project_skill_input_at_location(
    skill_dir: Path,
    skill_name: str,
    *,
    require_name_match: bool,
) -> ProjectSkillInput | None:
    project_root = _project_root_from_installed_path(
        skill_dir,
        skill_name,
        require_name_match=require_name_match,
    )
    if project_root is None:
        return None
    lock_path = project_root / "skills-lock.json"
    return ProjectSkillInput(
        project_root,
        lock_path,
        _matching_project_lock_entry(lock_path, skill_name),
    )


def _project_skill_input(
    skill_dir: Path, skill_name: str
) -> ProjectSkillInput | None:
    logical_skill = _absolute_path(skill_dir)
    resolved_skill = logical_skill.resolve()
    global_skill = _absolute_path(_shared_global_skills_root()) / skill_name
    candidates: list[ProjectSkillInput] = []
    seen: set[Path] = set()
    for location, require_name_match in (
        (logical_skill, True),
        (resolved_skill, False),
    ):
        if location in seen or location == global_skill:
            continue
        seen.add(location)
        candidate = _project_skill_input_at_location(
            location,
            skill_name,
            require_name_match=require_name_match,
        )
        if candidate is not None:
            candidates.append(candidate)

    private = next(
        (candidate for candidate in candidates if candidate.is_private_source),
        None,
    )
    if private is not None:
        return private
    project_roots = {
        candidate.project_root.resolve() for candidate in candidates
    }
    if len(project_roots) > 1:
        rendered = ", ".join(str(root) for root in sorted(project_roots))
        raise SyncError(
            f"Cannot determine ownership for {skill_name}; logical and resolved "
            f"paths belong to different lock-managed projects: {rendered}"
        )
    return candidates[0] if candidates else None


def _raise_project_private_source(project_root: Path, skill_name: str) -> None:
    raise SyncError(
        f"{skill_name} is a project-private skill source owned by the current "
        f"project repository: {project_root}. Ordinary revision must use that "
        "project's Git/worktree workflow for local validation, commit, and "
        "merge. sync-skill-repo must not publish or migrate it, bind global "
        "locks, push, or run a named Skills CLI update."
    )


def _reject_project_config_target(skill_dir: Path, skill_name: str) -> None:
    logical_skill = _absolute_path(skill_dir)
    for location in (logical_skill, logical_skill.resolve()):
        config_root = location.parent
        agents_root = config_root.parent
        if (
            config_root.name == "skills-config"
            and agents_root.name == ".agents"
        ):
            raise SyncError(
                f"{location} is project-owned skill configuration, not a skill "
                "publication target; deliver it only through the current project"
            )


def _active_installation(
    skill_dir: Path, lock_path: Path, skill_name: str
) -> bool:
    return skill_dir.is_dir() and _lock_tracks_skill(lock_path, skill_name)


def resolve_installation_scope(
    installed_skill: Path,
    skill_name: str,
    requested_scope: str,
    project_root: Path | None,
    lock_override: Path | None,
    *,
    require_tracked: bool,
    allow_no_project_context: bool = False,
) -> InstallationScope:
    installed_skill = _absolute_path(installed_skill)
    global_skills_root = _absolute_path(_shared_global_skills_root())
    global_skill = global_skills_root / skill_name
    global_lock = _global_skill_lock_path(global_skills_root)

    path_project_root = _project_root_from_installed_path(installed_skill, skill_name)
    if installed_skill == global_skill:
        inferred_scope = "global"
    elif path_project_root is not None:
        inferred_scope = "project"
    else:
        raise SyncError(
            "Cannot infer installation scope from path; expected "
            f"{global_skill} or <project>/.agents/skills/{skill_name}, not "
            f"{installed_skill}"
        )

    if requested_scope not in {"auto", inferred_scope}:
        raise SyncError(
            f"Requested {requested_scope} scope conflicts with installed path "
            f"for {inferred_scope} scope: {installed_skill}"
        )

    context_root = _absolute_path(project_root) if project_root else None
    if (
        inferred_scope == "global"
        and context_root is None
        and not allow_no_project_context
    ):
        raise SyncError(
            "Global installation requires --project-root for duplicate detection "
            "or explicit --no-project-context for a purely global operation"
        )
    if inferred_scope == "project":
        assert path_project_root is not None
        if context_root is not None and not _same_location(
            context_root, path_project_root
        ):
            raise SyncError(
                f"Project root {context_root} does not own installed skill "
                f"{installed_skill}"
            )
        context_root = _absolute_path(path_project_root)

    project_skill: Path | None = None
    canonical_project_lock: Path | None = None
    if context_root is not None:
        project_skill = context_root / ".agents" / "skills" / skill_name
        canonical_project_lock = context_root / "skills-lock.json"

    if inferred_scope == "project":
        assert context_root is not None
        expected_skill = context_root / ".agents" / "skills" / skill_name
        canonical_lock = context_root / "skills-lock.json"
        working_root = context_root
    else:
        expected_skill = global_skill
        canonical_lock = global_lock
        working_root = context_root or global_skills_root

    if lock_override is not None and not _same_location(
        lock_override, canonical_lock
    ):
        raise SyncError(
            f"Lock {lock_override.expanduser()} does not belong to "
            f"{inferred_scope} installation {expected_skill}; expected "
            f"{canonical_lock}"
        )

    project_lock = canonical_project_lock
    selected_global_lock = global_lock
    project_active = bool(
        project_skill is not None
        and project_lock is not None
        and _active_installation(project_skill, project_lock, skill_name)
    )
    global_active = _active_installation(
        global_skill, selected_global_lock, skill_name
    )
    if project_active and global_active:
        assert project_skill is not None and project_lock is not None
        raise SyncError(
            f"Conflicting project and global installations for {skill_name}: "
            f"{project_skill} ({project_lock}) and {global_skill} "
            f"({selected_global_lock}). Remove one scope before install or refresh."
        )
    if not require_tracked and (
        (inferred_scope == "project" and global_active)
        or (inferred_scope == "global" and project_active)
    ):
        opposite_scope = "global" if inferred_scope == "project" else "project"
        raise SyncError(
            f"Cannot create {inferred_scope} installation for {skill_name}; an "
            f"active {opposite_scope} installation already exists. Remove the "
            "unintended scope first."
        )

    selected_lock = canonical_lock
    if not _same_location(installed_skill, expected_skill):
        raise SyncError(
            f"Expected {inferred_scope} installation at {expected_skill}, "
            f"not {installed_skill}"
        )
    if require_tracked and not _lock_tracks_skill(selected_lock, skill_name):
        raise SyncError(
            f"{inferred_scope.capitalize()} refresh requires {skill_name} in "
            f"{selected_lock}"
        )
    return InstallationScope(
        inferred_scope,
        working_root,
        selected_lock,
        _absolute_path(expected_skill),
        context_root,
    )


def install_skill(args: argparse.Namespace) -> None:
    installed_skill = _absolute_path(Path(args.skill_dir))
    source_skill = Path(args.source_skill_dir).expanduser().resolve()
    skill_name = read_skill_name(source_skill)
    pnpm = shutil.which("pnpm")
    if pnpm is None:
        raise SyncError(
            "pnpm is not available; load the repository's configured nvm runtime first"
        )
    if args.agent == "*":
        raise SyncError("Install requires one explicit agent; '*' is not allowed")

    scope = resolve_installation_scope(
        installed_skill,
        skill_name,
        args.scope,
        Path(args.project_root) if args.project_root else None,
        Path(args.lock) if args.lock else None,
        require_tracked=False,
        allow_no_project_context=getattr(args, "no_project_context", False),
    )
    scope_arguments = [] if scope.name == "project" else ["--global"]

    command = [
        pnpm,
        "dlx",
        "skills",
        "add",
        args.source,
        "--skill",
        skill_name,
        "--agent",
        args.agent,
        *scope_arguments,
        "--yes",
    ]
    _run_installer_with_retry(
        command,
        cwd=scope.project_root,
        attempts=args.attempts,
        retry_delay=args.retry_delay,
        action=f"Installed {skill_name} for agent {args.agent}",
    )
    _verify_installed_skill(source_skill, installed_skill, scope.lock_path)


def refresh_skill(args: argparse.Namespace) -> None:
    installed_skill = _absolute_path(Path(args.skill_dir))
    source_skill = Path(args.source_skill_dir).expanduser().resolve()
    skill_name = read_skill_name(installed_skill)
    if read_skill_name(source_skill) != skill_name:
        raise SyncError("Installed and source skill names do not match")

    pnpm = shutil.which("pnpm")
    if pnpm is None:
        raise SyncError(
            "pnpm is not available; load the repository's configured nvm runtime first"
        )
    scope = resolve_installation_scope(
        installed_skill,
        skill_name,
        args.scope,
        Path(args.project_root) if args.project_root else None,
        Path(args.lock) if args.lock else None,
        require_tracked=True,
        allow_no_project_context=getattr(args, "no_project_context", False),
    )
    scope_flag = "-p" if scope.name == "project" else "-g"

    command = [pnpm, "dlx", "skills", "update", skill_name, scope_flag, "-y"]
    _run_installer_with_retry(
        command,
        cwd=scope.project_root,
        attempts=args.attempts,
        retry_delay=args.retry_delay,
        action=f"Refreshed {skill_name} with scoped command",
    )
    _verify_installed_skill(source_skill, installed_skill, scope.lock_path)


def resolve_named_update_targets(
    project_root: Path,
    skill_name: str,
    source: SourceContext,
) -> tuple[UpdateTarget, ...]:
    """Resolve Skills CLI ownership from lock entries, never from discovered paths."""

    root = _absolute_path(project_root)
    if not root.is_dir():
        raise SyncError(f"Update project context is not a directory: {root}")

    targets: list[UpdateTarget] = []
    project_lock = root / "skills-lock.json"
    project_skills = _cli_lock_skills(project_lock, "project")
    if skill_name in project_skills:
        _validate_installation_source(project_lock, skill_name, source)
        targets.append(
            UpdateTarget(
                "project",
                project_lock,
                root / ".agents" / "skills" / skill_name,
            )
        )

    global_skills = _absolute_path(_shared_global_skills_root())
    global_lock = _global_skill_lock_path(global_skills)
    global_skills_lock = _cli_lock_skills(global_lock, "global")
    if skill_name in global_skills_lock:
        global_entry = global_skills_lock[skill_name]
        if not isinstance(global_entry, dict) or not global_entry.get(
            "skillFolderHash"
        ):
            raise SyncError(
                f"Skills CLI cannot update {skill_name} from {global_lock}: "
                "the global lock entry has no skillFolderHash"
            )
        _validate_installation_source(global_lock, skill_name, source)
        targets.append(
            UpdateTarget(
                "global",
                global_lock,
                global_skills / skill_name,
            )
        )

    if not targets:
        raise SyncError(
            f"{skill_name} is not tracked by Skills CLI in {project_lock} or "
            f"{global_lock}; install it once with 'skills add' before publishing "
            "with automatic reinstall"
        )
    return tuple(targets)


def _source_git_tree_hash(source_skill: Path) -> str:
    source = source_skill.expanduser().resolve()
    repo = git_root(source)
    relative = source.relative_to(repo)
    value = run_git(repo, "rev-parse", f"HEAD:{relative.as_posix()}")
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise SyncError(f"Cannot resolve Git tree hash for published skill: {source}")
    return value


def refresh_named_skill(
    source_skill: Path,
    project_root: Path,
    targets: tuple[UpdateTarget, ...],
    *,
    attempts: int,
    retry_delay: float,
) -> None:
    """Refresh one named skill from a neutral cwd and verify every lock target."""

    skill_name = read_skill_name(source_skill)
    pnpm = shutil.which("pnpm")
    if pnpm is None:
        raise SyncError(
            "pnpm is not available; load the repository's configured nvm runtime first"
        )
    command = [pnpm, "dlx", "skills", "update", skill_name, "-y"]
    expected_git_tree_hash = (
        _source_git_tree_hash(source_skill)
        if any(target.scope == "global" for target in targets)
        else None
    )
    project_target = next(
        (target for target in targets if target.scope == "project"), None
    )
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="skill-named-update-") as temporary:
        neutral_root = Path(temporary).resolve()
        shadow_lock: Path | None = None
        real_lock_bytes: bytes | None = None
        if project_target is not None:
            shadow_lock = neutral_root / "skills-lock.json"
            real_lock_bytes = project_target.lock_path.read_bytes()
            shadow_lock.write_bytes(real_lock_bytes)
            agents = project_root / ".agents"
            if not agents.is_dir():
                raise SyncError(f"Project installation root is missing: {agents}")
            (neutral_root / ".agents").symlink_to(agents, target_is_directory=True)

        for attempt in range(1, attempts + 1):
            result = subprocess.run(
                command,
                cwd=neutral_root,
                check=False,
                capture_output=True,
                text=True,
            )
            output = "\n".join(
                part.strip() for part in (result.stdout, result.stderr) if part.strip()
            )
            normalized_output = output.lower()
            if any(marker in normalized_output for marker in ("eperm", "eacces", "operation not permitted", "permission denied")):
                raise SyncError(
                    "Named skill update failed with a non-retryable filesystem "
                    f"permission error. Command: {' '.join(command)}\n"
                    f"attempt {attempt}/{attempts}:\n{output or '<no installer output>'}"
                )

            if result.returncode == 0:
                try:
                    if project_target is not None and shadow_lock is not None:
                        assert real_lock_bytes is not None
                        if project_target.lock_path.read_bytes() != real_lock_bytes:
                            raise SyncError(
                                f"Project lock changed during named update: {project_target.lock_path}"
                            )
                        updated = shadow_lock.read_bytes()
                        temporary_lock = project_target.lock_path.with_name(
                            f".{project_target.lock_path.name}.sync-skill-repo.tmp"
                        )
                        temporary_lock.write_bytes(updated)
                        temporary_lock.replace(project_target.lock_path)
                        real_lock_bytes = updated
                    for target in targets:
                        _verify_installed_skill(
                            source_skill,
                            target.installed_skill,
                            target.lock_path,
                            expected_git_tree_hash if target.scope == "global" else None,
                        )
                except SyncError as exc:
                    failures.append(
                        f"attempt {attempt}/{attempts}, verification failed:\n{exc}\n"
                        f"{output or '<no installer output>'}"
                    )
                else:
                    if failures:
                        print("Previous named update attempts failed:")
                        for failure in failures:
                            print(failure)
                    if output:
                        print(output)
                    print(
                        f"Refreshed tracked {skill_name} installations from neutral cwd "
                        f"on attempt {attempt}/{attempts}."
                    )
                    return
            else:
                failures.append(
                    f"attempt {attempt}/{attempts}, exit {result.returncode}:\n"
                    f"{output or '<no installer output>'}"
                )
            if attempt < attempts and retry_delay:
                time.sleep(retry_delay)

    raise SyncError(
        f"Named skill update failed after {attempts} attempts. "
        f"Command: {' '.join(command)}\n" + "\n\n".join(failures)
    )


def _resolve_publish_receipt(
    args: argparse.Namespace,
) -> tuple[PublishReceipt, Path, Target | None]:
    local_skill = _absolute_path(Path(args.skill_dir))
    _reject_package_input(local_skill, "Skill input")
    _reject_package_input(local_skill.resolve(), "Resolved skill input")
    _reject_project_config_target(local_skill, local_skill.name)
    skill_name = read_skill_name(local_skill)
    project_input = _project_skill_input(local_skill, skill_name)
    if project_input is not None and project_input.is_private_source:
        _raise_project_private_source(project_input.project_root, skill_name)
    is_project_installation = project_input is not None
    logical_project_root = (
        project_input.project_root if project_input is not None else None
    )
    direct_source = (
        None
        if is_project_installation
        else _direct_source_context(local_skill.resolve())
    )
    target: Target | None = None
    automatic_project_root: Path | None = None
    if direct_source is not None:
        source = direct_source
    else:
        registry_path = Path(args.registry).expanduser().resolve()
        target = resolve_target(
            local_skill,
            skill_name,
            registry_path,
            Path(args.repo) if args.repo else None,
            Path(args.destination) if args.destination else None,
        )
        source = _source_context_in_repo(
            target.repo, target.destination, require_tracked=False
        )
        automatic_project_root = logical_project_root

    update_root: Path | None = None
    update_targets: tuple[UpdateTarget, ...] = ()
    if args.reinstall:
        update_root = _absolute_path(
            Path(args.project_root) if args.project_root else (
                automatic_project_root or Path.cwd()
            )
        )
        update_targets = resolve_named_update_targets(
            update_root,
            skill_name,
            source,
        )

    receipt = PublishReceipt(
        source=source,
        update_root=update_root,
        update_targets=update_targets,
        push_enabled=args.push,
        reinstall_enabled=args.reinstall,
    )
    print(f"Publish source: {source.skill_dir}")
    print(f"Source repository: {source.repo}")
    print(f"Push enabled: {str(args.push).lower()}")
    print(f"Reinstall enabled: {str(args.reinstall).lower()}")
    if update_root is not None:
        print(f"Update context: {update_root}")
        for update_target in update_targets:
            print(
                f"Tracked {update_target.scope} update: "
                f"{update_target.lock_path}"
            )
    return receipt, local_skill, target


def _publish_direct_source(args: argparse.Namespace, receipt: PublishReceipt) -> None:
    context = receipt.source
    _refresh_source_upstream(context)
    _check_source_repo(
        context,
        allow_dirty=args.allow_dirty,
        allow_skill_changes=args.push,
        expected_upstream_head=args.expected_upstream_head if args.push else None,
        expected_source_head=args.expected_source_head if args.push else None,
    )
    validate_skill(context.skill_dir)
    run_skill_tests(context.skill_dir)
    if not args.push:
        print("Push skipped; verified source matches its upstream state.")
        return
    commit = _commit_skill(
        context, args.message or f"feat: publish {context.skill_dir.name} skill"
    )
    push_source_with_retry(
        context, args.push_attempts, args.push_retry_delay
    )
    if commit:
        print(f"Committed source skill: {commit}")
    print(f"Pushed: {context.branch} -> {context.upstream}")


def _check_project_copy_worktree(local_skill: Path) -> None:
    project_root = _project_root_from_installed_path(
        _absolute_path(local_skill), local_skill.name
    )
    if project_root is None:
        return
    try:
        repo = git_root(project_root)
    except SyncError:
        return
    unmerged = run_git(repo, "diff", "--name-only", "--diff-filter=U")
    if unmerged:
        raise SyncError(
            "Originating project has unresolved merge conflicts; publishing must "
            f"not copy them:\n{unmerged}"
        )


def _publish_project_copy(
    args: argparse.Namespace,
    receipt: PublishReceipt,
    local_skill: Path,
    target: Target,
) -> None:
    _check_project_copy_worktree(local_skill)
    context = receipt.source
    _refresh_source_upstream(context)
    _check_source_repo(
        context,
        allow_dirty=args.allow_dirty,
        allow_skill_changes=False,
        expected_upstream_head=args.expected_upstream_head if args.push else None,
        expected_source_head=args.expected_source_head if args.push else None,
    )
    changes, preserved = copy_plan(local_skill, target.destination)
    for action, relative in changes:
        print(f"{action}: {relative}")
    for relative in preserved:
        print(f"PRESERVE: {relative}")
    if changes and not args.push:
        raise SyncError(
            "--no-push cannot reinstall a project copy that differs from its "
            "published source"
        )
    if args.push and changes:
        apply_copy(local_skill, target.destination)
    validate_skill(target.destination)
    run_skill_tests(target.destination)
    if not args.push:
        print("Push skipped; verified project copy matches published source.")
        return
    commit = _commit_skill(
        context, args.message or f"feat: sync {local_skill.name} skill"
    )
    push_source_with_retry(
        context, args.push_attempts, args.push_retry_delay
    )
    if commit:
        print(f"Committed source skill: {commit}")
    print(f"Pushed: {context.branch} -> {context.upstream}")


def publish_skill(args: argparse.Namespace) -> None:
    if getattr(args, "frely", False):
        publish_frely(args)
        return
    if not args.push and not args.reinstall:
        raise SyncError("Publish requires at least one of push or reinstall")
    receipt, local_skill, target = _resolve_publish_receipt(args)
    if target is None:
        _publish_direct_source(args, receipt)
    elif local_skill.resolve() == receipt.source.skill_dir.resolve():
        _check_project_copy_worktree(local_skill)
        _publish_direct_source(args, receipt)
    else:
        _publish_project_copy(args, receipt, local_skill, target)

    if not args.reinstall:
        print("Reinstall skipped by --no-reinstall.")
        return
    assert receipt.update_root is not None
    refresh_named_skill(
        receipt.source.skill_dir,
        receipt.update_root,
        receipt.update_targets,
        attempts=args.attempts,
        retry_delay=args.retry_delay,
    )
    print("Publish completed: requested push and reinstall steps succeeded.")


# --- Frely publication (publish --frely) -------------------------------------
# Deterministic author-side entry: parse the SKILL.md metadata.frely identity
# (mirroring frely-cli parseFrelySkillIdentity), run the client denylist
# precheck (mirroring the relay publish gate, plus refusing a skills-config/
# directory outright), validate config.schema.json against the manifest.config
# contract, then delegate packaging + skills.publish to `frely item publish`,
# which embeds config.schema.json verbatim as manifest.config. A denylist hit
# fails locally; no request is sent.

_FRELY_REF = re.compile(r"^([A-Za-z0-9][A-Za-z0-9-]{0,63})/([a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?)$")
_IDENTITY_NUMBER = re.compile(
    r"(?<![0-9A-Za-z])([0-9]{6})((?:19|20)[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])[0-9]{3}[0-9Xx](?![0-9A-Za-z])"
)
_IDENTITY_REGION_PREFIXES = {
    "11", "12", "13", "14", "15", "21", "22", "23", "31", "32", "33", "34", "35", "36", "37",
    "41", "42", "43", "44", "45", "46", "50", "51", "52", "53", "54", "61", "62", "63", "64",
    "65", "71", "81", "82",
}
_FRELY_SCAN_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".ruff_cache"}
_CONFIG_FIELD_KEYS = {"name", "sensitivity", "required", "suggestedScope", "description"}


def _contains_identity_number(text: str) -> bool:
    import datetime

    for match in _IDENTITY_NUMBER.finditer(text):
        region, year, month, day = match.groups()
        if region[:2] not in _IDENTITY_REGION_PREFIXES:
            continue
        try:
            birth = datetime.date(int(year), int(month), int(day))
        except ValueError:
            continue
        if birth > datetime.date.today():
            continue
        return True
    return False


def _frontmatter(text: str) -> str | None:
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.DOTALL)
    return match.group(1) if match else None


def _yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value.split(" #", 1)[0].strip()


def _parse_flow_mapping(raw: str) -> dict[str, str] | None:
    """Parse a one-level YAML flow mapping `{key: value, ...}` of scalars."""
    value = raw.strip()
    if not (value.startswith("{") and value.endswith("}")):
        return None
    inner = value[1:-1].strip()
    result: dict[str, str] = {}
    if not inner:
        return result
    # Split on commas that are not inside a nested flow mapping.
    parts, depth, current = [], 0, ""
    for char in inner:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    for part in parts:
        if ":" not in part:
            return None
        key, _, item = part.partition(":")
        result[_yaml_scalar(key)] = item.strip()
    return result


def parse_frely_identity(skill_dir: Path) -> dict[str, str]:
    """The metadata.frely identity SKILL.md declares; malformed or missing is an error.

    Mirrors frely-cli parseFrelySkillIdentity: only `ref` and `channel` are
    identity fields, ref is username/skill-name, channel defaults to stable.
    Supports the block mapping and one-level flow mappings authors write.
    """
    skill_file = skill_dir / "SKILL.md"
    if not skill_file.is_file():
        raise SyncError(f"Missing {skill_file}")
    frontmatter = _frontmatter(skill_file.read_text(encoding="utf-8"))
    fields: dict[str, str] | None = None
    if frontmatter is not None:
        lines = frontmatter.splitlines()
        for index, line in enumerate(lines):
            if not re.match(r"^metadata:\s*(.*)$", line):
                continue
            rest = re.match(r"^metadata:\s*(.*)$", line).group(1).strip()
            if rest:
                metadata = _parse_flow_mapping(rest)
                if metadata is not None and "frely" in metadata:
                    fields = _parse_flow_mapping(metadata["frely"])
                break
            # Block mapping: children are indented under `metadata:`.
            child_indent = None
            for child_index in range(index + 1, len(lines)):
                child = lines[child_index]
                if not child.strip() or child.lstrip().startswith("#"):
                    continue
                indent = len(child) - len(child.lstrip())
                if indent == 0:
                    break
                if child_indent is None:
                    child_indent = indent
                if indent != child_indent:
                    continue
                frely_match = re.match(r"^\s*frely:\s*(.*)$", child)
                if not frely_match:
                    continue
                frely_rest = frely_match.group(1).strip()
                if frely_rest:
                    fields = _parse_flow_mapping(frely_rest)
                else:
                    fields = {}
                    for grandchild in lines[child_index + 1:]:
                        if not grandchild.strip() or grandchild.lstrip().startswith("#"):
                            continue
                        g_indent = len(grandchild) - len(grandchild.lstrip())
                        if g_indent <= child_indent:
                            break
                        item = re.match(r"^\s*([A-Za-z0-9_-]+):\s*(.*)$", grandchild)
                        if item:
                            fields[item.group(1)] = _yaml_scalar(item.group(2))
                break
            break
    if fields is None:
        raise SyncError(
            "SKILL.md declares no metadata.frely identity; add "
            "metadata: {frely: {ref: username/skill-name, channel: stable}} "
            "before publishing to Frely"
        )
    for key in fields:
        if key not in {"ref", "channel"}:
            raise SyncError(f"SKILL.md metadata.frely.{key} is not a Frely identity field")
    ref = _yaml_scalar(fields.get("ref", ""))
    parts = _FRELY_REF.match(ref)
    if not parts:
        raise SyncError(
            "SKILL.md metadata.frely.ref must be username/skill-name, for example ada/review"
        )
    channel = _yaml_scalar(fields.get("channel", "stable")) or "stable"
    if channel not in {"stable", "beta"}:
        raise SyncError("SKILL.md metadata.frely.channel must be stable or beta")
    return {"ref": ref, "username": parts.group(1), "slug": parts.group(2), "channel": channel}


def frely_denylist_precheck(skill_dir: Path) -> list[Path]:
    """Refuse a package carrying real user configuration; return publishable files.

    Mirrors the relay gate (skills-config/, _raw/, *.local.yaml/*.local.yml,
    identity-number-shaped text) and names the offending path, never the
    number. Runs before any request is sent.
    """
    files: list[Path] = []
    for root, dirs, names in os.walk(skill_dir):
        dirs[:] = sorted(d for d in dirs if d not in _FRELY_SCAN_SKIP_DIRS)
        for name in sorted(names):
            path = Path(root) / name
            relative = path.relative_to(skill_dir)
            segments = [part.casefold() for part in relative.parts]
            if "skills-config" in segments:
                raise SyncError(
                    f"The package contains {relative}: Skill config data (skills-config/) "
                    "must not be published; declare the fields in config.schema.json instead"
                )
            if "_raw" in segments:
                raise SyncError(
                    f"The package contains {relative}: raw working data (_raw/) must not be published"
                )
            if segments[-1].endswith((".local.yaml", ".local.yml")):
                raise SyncError(
                    f"The package contains {relative}: local config files (*.local.yaml) "
                    "hold private data and must not be published"
                )
            if path.is_symlink():
                raise SyncError(f"{relative} is a symbolic link; replace it with the real file before publishing")
            files.append(relative)
    for relative in files:
        try:
            text = (skill_dir / relative).read_bytes().decode("utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if "\0" in text:
            continue
        if _contains_identity_number(text):
            raise SyncError(
                f"The file {relative} contains a string shaped like a Chinese resident "
                "identity number; remove personal data from the package before publishing"
            )
    if Path("SKILL.md") not in files:
        raise SyncError(f"Missing {skill_dir / 'SKILL.md'}")
    return files


def validate_config_schema(skill_dir: Path) -> dict[str, object] | None:
    """Validate config.schema.json against the manifest.config contract (relay-strict).

    The file is embedded verbatim as manifest.config by `frely item publish`;
    unknown keys (for example a resolver-only `default`) are refused here so
    the author fixes the declaration instead of getting a server 400.
    """
    schema_file = skill_dir / "config.schema.json"
    if not schema_file.is_file():
        return None
    try:
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SyncError(f"config.schema.json is not valid JSON: {exc}") from exc
    if not isinstance(schema, dict) or set(schema) - {"fields"}:
        raise SyncError("config.schema.json must be an object with only a 'fields' list (manifest.config)")
    fields = schema.get("fields")
    if not isinstance(fields, list) or len(fields) > 64:
        raise SyncError("config.schema.json fields must be a list of at most 64")
    seen: set[str] = set()
    for index, field in enumerate(fields):
        where = f"config.schema.json fields[{index}]"
        if not isinstance(field, dict):
            raise SyncError(f"{where} must be an object")
        unknown = set(field) - _CONFIG_FIELD_KEYS
        if unknown:
            raise SyncError(
                f"{where} has unsupported key(s) {sorted(unknown)}; manifest.config fields "
                "declare only name/sensitivity/required/suggestedScope/description "
                "(resolver-only keys such as 'default' do not publish)"
            )
        name = field.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", name):
            raise SyncError(f"{where}.name must be an identifier")
        if name in seen:
            raise SyncError(f"config.schema.json declares {name} more than once")
        seen.add(name)
        if field.get("sensitivity") not in {"public", "private", "secret"}:
            raise SyncError(f"{where}.sensitivity must be public, private or secret")
        if not isinstance(field.get("required"), bool):
            raise SyncError(f"{where}.required must be true or false")
        if field.get("suggestedScope") not in {"project", "global"}:
            raise SyncError(f"{where}.suggestedScope must be project or global")
        description = field.get("description")
        if not isinstance(description, str) or not description.strip() or len(description) > 200:
            raise SyncError(f"{where}.description must be short text")
    return schema


def publish_frely(args: argparse.Namespace) -> dict[str, object]:
    """Publish one skill folder to Frely and emit a JSON receipt."""
    for flag in ("repo", "destination", "project_root", "message",
                 "expected_upstream_head", "expected_source_head"):
        if getattr(args, flag, None):
            raise SyncError(f"--{flag.replace('_', '-')} does not combine with --frely")
    skill_dir = Path(args.skill_dir).expanduser()
    if not skill_dir.is_dir():
        raise SyncError(f"Skill directory does not exist: {skill_dir}")
    skill_dir = skill_dir.resolve()
    identity = parse_frely_identity(skill_dir)
    files = frely_denylist_precheck(skill_dir)
    schema = validate_config_schema(skill_dir)
    receipt: dict[str, object] = {
        "schema": "sync-skill-repo.publish-frely-receipt.v1",
        "ref": identity["ref"],
        "channel": identity["channel"],
        "slug": identity["slug"],
        "skillDir": str(skill_dir),
        "fileCount": len(files),
        "configFields": [field["name"] for field in schema["fields"]] if schema else [],
        "dryRun": bool(args.dry_run),
        "completed": False,
        # Extensible provenance for later bidirectional skill sync
        # (newest-wins across devices): where this version came from and
        # what it was based on. parentVersion stays null until the server
        # reports the version this publish superseded.
        "provenance": {
            "sourceDevice": socket.gethostname(),
            "publishedAt": datetime.now(timezone.utc).isoformat(),
            "parentVersion": None,
        },
    }
    if args.dry_run:
        receipt["completed"] = True
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
        return receipt
    frely_bin = args.frely_bin or os.environ.get("FRELY_BIN") or "frely"
    if args.manifest:
        # frely-cli 0.84.0 `item publish` accepts no --manifest flag
        # (verified live 2026-12-22); forwarding it dies with a bare usage
        # error and dropping it would silently lose the declaration.
        raise SyncError(
            "--manifest is not supported by `frely item publish` (cli 0.84.0); "
            "declare requires/permissions through the skills.publish manifest "
            "argument, or omit --manifest to keep the previous version's manifest"
        )
    command = [frely_bin, "item", "publish", str(skill_dir), "--slug", identity["slug"]]
    for premium in args.premium or []:
        command += ["--premium", premium]
    command.append("--json")
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=300)
    except OSError as exc:
        raise SyncError(f"Cannot run {frely_bin} item publish: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise SyncError(
            "frely item publish failed: " + (detail[-1] if detail else f"exit {completed.returncode}")
        )
    result = None
    for line in reversed(completed.stdout.strip().splitlines()):
        try:
            result = json.loads(line)
            break
        except json.JSONDecodeError:
            continue
    if not isinstance(result, dict) or "version" not in result:
        raise SyncError("frely item publish returned no JSON receipt")
    install_name = str(result.get("installName", ""))
    if install_name and install_name != identity["ref"]:
        raise SyncError(
            f"Published as {install_name}, not the declared {identity['ref']}; "
            "check which Frely account this computer is signed in to"
        )
    receipt.update({
        "completed": True,
        "installName": install_name or identity["ref"],
        "version": result.get("version"),
        "created": result.get("created"),
        "unchanged": result.get("unchanged"),
        "notices": result.get("notices", []),
    })
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return receipt


def _reject_package_input(path: Path, label: str) -> None:
    parts = [part.casefold() for part in _absolute_path(path).parts]
    if "node_modules" in parts or any(
        parts[index:index + 2] == ["package", "node_modules"]
        for index in range(len(parts) - 1)
    ):
        raise SyncError(f"{label} inside package/node_modules is not trusted source: {path}")


def publish_batch(args: argparse.Namespace) -> dict[str, object]:
    """Publish explicit skills from one source repo and emit one receipt."""

    receipt: dict[str, object] = {
        "schema": "sync-skill-repo.publish-receipt.v2",
        "status": "failed",
        "completed": False,
        "skills": [],
        "git": {"commit": None, "push": "not_started"},
    }
    try:
        repo = Path(args.repo).expanduser().resolve()
        _reject_package_input(repo, "Source repository")
        if not repo.is_dir() or git_root(repo) != repo:
            raise SyncError(f"--repo must be a Git worktree root: {repo}")
        names = list(dict.fromkeys(args.skill))
        if not names or len(names) != len(args.skill):
            raise SyncError("publish-batch requires a non-empty unique --skill list")
        private_host = (args.private_host or "").lower().strip() or None
        if args.private_host and not private_host:
            raise SyncError("--private-host must be a non-empty host name")
        if private_host and args.project_root:
            raise SyncError(
                "--project-root is a Skills CLI update option and cannot combine "
                "with --private-host; use --install-root"
            )
        install_roots = _resolve_private_install_roots(args, private_host, repo)
        if private_host:
            receipt["mode"] = "private-host"
            receipt["private_host"] = private_host
            receipt["install_roots"] = []

        contexts: list[SourceContext] = []
        skill_receipts: list[dict[str, object]] = []
        for name in names:
            if not re.fullmatch(r"[a-z0-9-]+", name):
                raise SyncError(f"Invalid explicit skill name: {name}")
            skill_dir = repo / "skills" / name
            _reject_package_input(skill_dir, "Skill input")
            if read_skill_name(skill_dir) != name:
                raise SyncError(f"Invalid skill input: {name}")
            context = _source_context_in_repo(
                repo,
                skill_dir,
                require_tracked=True,
                allowed_host=private_host or "github.com",
            )
            contexts.append(context)
            skill_receipts.append(
                {"name": name, "path": str(context.skill_relative), "validation": "pending", "tests": "pending", "update": "not_started"}
            )
        source = contexts[0]
        if any(
            (item.branch, item.upstream, item.upstream_push_url)
            != (source.branch, source.upstream, source.upstream_push_url)
            for item in contexts[1:]
        ):
            raise SyncError("Explicit skills do not share one branch and upstream")

        include_paths: list[Path] = []
        for raw in args.include_path:
            path = Path(raw)
            destination, normalized = contained_path(repo, path)
            _reject_package_input(destination, "Included path")
            include_paths.append(normalized)
        allowed = [context.skill_relative for context in contexts] + include_paths
        changed = _git_changed_paths(repo)
        unmerged = run_git(repo, "diff", "--name-only", "--diff-filter=U")
        if unmerged:
            raise SyncError(f"Source repository has unresolved conflicts:\n{unmerged}")
        outside = sorted(
            path for path in changed if not any(_inside(path, root) for root in allowed)
        )
        if outside:
            raise SyncError(
                "Source repository has changes outside explicit publish paths:\n"
                + "\n".join(str(path) for path in outside)
            )

        _refresh_source_upstream(source)
        upstream_head = run_git(repo, "rev-parse", source.upstream)
        source_head_before = run_git(repo, "rev-parse", "HEAD")
        behind = _source_behind(source)
        if behind:
            raise SyncError(f"Source branch is behind or diverged from {source.upstream}")
        ahead = _source_ahead(source)
        if ahead:
            if changed:
                raise SyncError("Existing ahead commits and uncommitted publish changes must be separated")
            if (
                args.expected_upstream_head != upstream_head
                or args.expected_source_head != source_head_before
            ):
                raise SyncError(
                    "Existing ahead commits require exact --expected-upstream-head "
                    "and --expected-source-head authorization"
                )

        receipt.update(
            {
                "source_repo": str(repo),
                "branch": source.branch,
                "upstream": source.upstream,
                "upstream_head": upstream_head,
                "source_head_before": source_head_before,
                "skills": skill_receipts,
                "explicit_paths": [str(path) for path in allowed],
            }
        )

        update_targets: dict[str, tuple[UpdateTarget, ...]] = {}
        update_root = _absolute_path(Path(args.project_root)) if args.project_root else repo
        if args.reinstall and not private_host:
            for context in contexts:
                update_targets[context.skill_dir.name] = resolve_named_update_targets(
                    update_root, context.skill_dir.name, context
                )

        for context, item in zip(contexts, skill_receipts):
            validate_skill(context.skill_dir)
            item["validation"] = "passed"
            item["tests"] = run_skill_tests(context.skill_dir)

        commit = None
        if changed:
            run_git(repo, "add", "--", *(str(path) for path in allowed))
            staged = {
                Path(line)
                for line in run_git(repo, "diff", "--cached", "--name-only").splitlines()
                if line
            }
            unexpected_staged = sorted(
                path for path in staged if not any(_inside(path, root) for root in allowed)
            )
            if unexpected_staged:
                raise SyncError("Refusing unrelated staged paths: " + ", ".join(map(str, unexpected_staged)))
            if staged:
                run_git(repo, "commit", "-m", args.message or f"refactor: publish {len(names)} skills", "--", *(str(path) for path in allowed))
                commit = run_git(repo, "rev-parse", "HEAD")
        source_head_after = run_git(repo, "rev-parse", "HEAD")
        receipt["source_head_after"] = source_head_after
        receipt["git"] = {"commit": commit, "push": "skipped" if not args.push else "pending"}

        if args.push:
            push_source_with_retry(source, args.push_attempts, args.push_retry_delay)
            receipt["git"] = {"commit": commit, "push": "succeeded", "remote_head": source_head_after}

        if args.reinstall:
            if private_host:
                _apply_private_install_roots(
                    receipt, install_roots, contexts, skill_receipts
                )
            else:
                for context, item in zip(contexts, skill_receipts):
                    item["update"] = "pending"
                    try:
                        refresh_named_skill(
                            context.skill_dir,
                            update_root,
                            update_targets[context.skill_dir.name],
                            attempts=args.attempts,
                            retry_delay=args.retry_delay,
                        )
                    except SyncError:
                        item["update"] = "failed"
                        raise
                    item["update"] = "verified"

        receipt["status"] = "completed"
        receipt["completed"] = True
    except SyncError as exc:
        receipt["error"] = str(exc)
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return receipt


def sync_skill(args: argparse.Namespace) -> None:
    logical_skill = _absolute_path(Path(args.skill_dir))
    _reject_package_input(logical_skill, "Skill input")
    _reject_package_input(logical_skill.resolve(), "Resolved skill input")
    _reject_project_config_target(logical_skill, logical_skill.name)
    skill_name = read_skill_name(logical_skill)
    registry_path = Path(args.registry).expanduser().resolve()
    target = resolve_target(
        logical_skill,
        skill_name,
        registry_path,
        Path(args.repo) if args.repo else None,
        Path(args.destination) if args.destination else None,
    )
    skill_dir = logical_skill.resolve()
    source_root = git_root(skill_dir)
    if source_root == target.repo:
        raise SyncError(
            "Project skill is already inside its resolved source repository"
        )

    branch = run_git(target.repo, "branch", "--show-current")
    if not branch:
        raise SyncError(f"Source repository is in detached HEAD state: {target.repo}")
    upstream = run_git(
        target.repo,
        "rev-parse",
        "--abbrev-ref",
        "--symbolic-full-name",
        "@{upstream}",
        check=False,
    )
    if not upstream:
        raise SyncError(f"Current branch '{branch}' has no configured upstream")

    source_relative = skill_dir.relative_to(source_root)
    source_status = run_git(
        source_root, "status", "--short", "--", str(source_relative)
    )
    if source_status and not args.allow_source_dirty:
        raise SyncError(
            "Project skill has uncommitted changes; confirm this version and rerun "
            f"with --allow-source-dirty:\n{source_status}"
        )

    destination_status = run_git(target.repo, "status", "--short")
    if destination_status and not args.allow_dirty:
        raise SyncError(
            "Source repository has uncommitted changes; choose 先提交 or 先忽略. "
            f"Use --allow-dirty only for 先忽略:\n{destination_status}"
        )
    overlap = run_git(
        target.repo,
        "status",
        "--short",
        "--",
        str(target.destination_relative),
    )
    if overlap:
        raise SyncError(
            f"Dirty source-repository changes overlap {target.destination_relative}:\n{overlap}"
        )

    ahead = run_git(target.repo, "rev-list", "--count", f"{upstream}..HEAD")
    changes, preserved = copy_plan(skill_dir, target.destination)
    print(f"Project skill: {skill_dir}")
    print(f"Source repository: {target.repo}")
    print(f"Destination: {target.destination}")
    if target.source_id:
        print(f"Resolved source: {target.source_id} via {target.lock_path}")
    else:
        print("Resolved source: explicit --repo/--destination")
    print(f"Branch: {branch} -> {upstream}")
    print(f"Existing unpushed commits: {ahead}")
    for action, relative in changes:
        print(f"{action}: {relative}")
    for relative in preserved:
        print(f"PRESERVE: {relative}")
    if not changes:
        print("No content changes to synchronize.")
        return
    if args.dry_run:
        return

    apply_copy(skill_dir, target.destination)
    validate_skill(target.destination)
    run_skill_tests(target.destination)
    run_git(target.repo, "add", "--", str(target.destination_relative))
    staged = run_git(
        target.repo,
        "diff",
        "--cached",
        "--name-only",
        "--",
        str(target.destination_relative),
    )
    if not staged:
        print("No synchronized Git changes to commit.")
        return
    message = args.message or f"feat: sync {skill_name} skill"
    run_git(
        target.repo,
        "commit",
        "-m",
        message,
        "--",
        str(target.destination_relative),
    )
    commit_sha = run_git(target.repo, "rev-parse", "HEAD")
    push_with_retry(target.repo, args.push_attempts, args.push_retry_delay)
    print(f"Committed: {commit_sha} {message}")
    print(f"Pushed: {branch} -> {upstream}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Register shared skill repositories and publish shared skill changes"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    register = subparsers.add_parser(
        "register", help="register a local source repository"
    )
    register.add_argument("repo")
    register.add_argument("--source")
    register.add_argument("--alias", action="append", default=[])
    register.add_argument("--registry", default=str(default_registry_path()))

    publish = subparsers.add_parser(
        "publish",
        help="push and refresh one named skill through its matching CLI locks",
    )
    publish.add_argument(
        "skill_dir", help="shared source skill or lock-managed project copy"
    )
    publish.add_argument("--repo")
    publish.add_argument("--destination")
    publish.add_argument("--registry", default=str(default_registry_path()))
    publish.add_argument("--message")
    publish.add_argument(
        "--push", action=argparse.BooleanOptionalAction, default=True
    )
    publish.add_argument(
        "--reinstall", action=argparse.BooleanOptionalAction, default=True
    )
    publish.add_argument(
        "--project-root",
        help="project context whose lock is checked together with the global lock",
    )
    publish.add_argument("--allow-dirty", action="store_true")
    publish.add_argument("--expected-upstream-head")
    publish.add_argument("--expected-source-head")
    publish.add_argument("--push-attempts", type=_positive_int, default=3)
    publish.add_argument(
        "--push-retry-delay", type=_non_negative_float, default=2.0
    )
    publish.add_argument("--attempts", type=_positive_int, default=3)
    publish.add_argument("--retry-delay", type=_non_negative_float, default=2.0)
    publish.add_argument(
        "--frely",
        action="store_true",
        help="publish to Frely instead of the Git source repo: read metadata.frely "
        "identity, run the denylist precheck, delegate to `frely item publish` "
        "(config.schema.json becomes manifest.config)",
    )
    publish.add_argument(
        "--dry-run",
        action="store_true",
        help="with --frely: identity, denylist and config-schema precheck only, no request",
    )
    publish.add_argument("--frely-bin", help="frely CLI binary (default: $FRELY_BIN or frely)")
    publish.add_argument(
        "--manifest",
        help="with --frely: capability manifest JSON file (requires/permissions) "
        "passed to frely item publish --manifest",
    )
    publish.add_argument(
        "--premium", action="append", default=[],
        help="with --frely: premium path passed to frely item publish (repeatable)",
    )

    publish_batch_parser = subparsers.add_parser(
        "publish-batch",
        help="validate, test, commit, push, update, and verify explicit skills from one repo",
    )
    publish_batch_parser.add_argument("--repo", required=True)
    publish_batch_parser.add_argument("--skill", action="append", required=True)
    publish_batch_parser.add_argument("--include-path", action="append", default=[])
    publish_batch_parser.add_argument(
        "--private-host",
        help="authorize one private Git host (for example an internal GitLab) "
        "instead of github.com for the source repository upstream",
    )
    publish_batch_parser.add_argument(
        "--install-root",
        action="append",
        default=[],
        help="<project>/.agents/skills directory that receives verified skill "
        "copies after push; requires --private-host",
    )
    publish_batch_parser.add_argument("--project-root")
    publish_batch_parser.add_argument("--message")
    publish_batch_parser.add_argument("--expected-upstream-head")
    publish_batch_parser.add_argument("--expected-source-head")
    publish_batch_parser.add_argument(
        "--push", action=argparse.BooleanOptionalAction, default=True
    )
    publish_batch_parser.add_argument(
        "--reinstall", action=argparse.BooleanOptionalAction, default=True
    )
    publish_batch_parser.add_argument("--push-attempts", type=_positive_int, default=3)
    publish_batch_parser.add_argument(
        "--push-retry-delay", type=_non_negative_float, default=2.0
    )
    publish_batch_parser.add_argument("--attempts", type=_positive_int, default=3)
    publish_batch_parser.add_argument("--retry-delay", type=_non_negative_float, default=2.0)

    sync = subparsers.add_parser(
        "sync", help="sync a lock-managed or explicit copy to a shared source"
    )
    sync.add_argument("skill_dir")
    sync.add_argument("--repo")
    sync.add_argument("--destination")
    sync.add_argument("--registry", default=str(default_registry_path()))
    sync.add_argument("--message")
    sync.add_argument("--allow-source-dirty", action="store_true")
    sync.add_argument("--allow-dirty", action="store_true")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--push-attempts", type=_positive_int, default=3)
    sync.add_argument("--push-retry-delay", type=_non_negative_float, default=2.0)

    refresh = subparsers.add_parser(
        "refresh", help="retry and verify one scoped post-publish skill refresh"
    )
    refresh.add_argument("skill_dir", help="installed skill directory")
    refresh.add_argument(
        "--source-skill-dir",
        required=True,
        help="pushed source skill directory used for exact comparison",
    )
    refresh.add_argument(
        "--scope", choices=("auto", "project", "global"), default="auto"
    )
    refresh.add_argument("--project-root")
    refresh.add_argument("--no-project-context", action="store_true")
    refresh.add_argument("--lock")
    refresh.add_argument("--attempts", type=_positive_int, default=3)
    refresh.add_argument("--retry-delay", type=_non_negative_float, default=2.0)

    install = subparsers.add_parser(
        "install", help="install and verify one skill for one explicit agent"
    )
    install.add_argument("source", help="Skills CLI repository source")
    install.add_argument("skill_dir", help="expected installed skill directory")
    install.add_argument(
        "--source-skill-dir",
        required=True,
        help="pushed source skill directory used for exact comparison",
    )
    install.add_argument(
        "--scope", choices=("auto", "project", "global"), default="auto"
    )
    install.add_argument("--agent", default="codex")
    install.add_argument("--project-root")
    install.add_argument("--no-project-context", action="store_true")
    install.add_argument("--lock")
    install.add_argument("--attempts", type=_positive_int, default=3)
    install.add_argument("--retry-delay", type=_non_negative_float, default=2.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "register":
            entry = register_repository(
                Path(args.repo),
                Path(args.registry).expanduser().resolve(),
                args.source,
                args.alias,
            )
            print(json.dumps(entry, ensure_ascii=False, indent=2))
        elif args.command == "publish":
            publish_skill(args)
        elif args.command == "publish-batch":
            receipt = publish_batch(args)
            return 0 if receipt["completed"] else 2
        elif args.command == "sync":
            sync_skill(args)
        elif args.command == "refresh":
            refresh_skill(args)
        else:
            install_skill(args)
    except SyncError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
