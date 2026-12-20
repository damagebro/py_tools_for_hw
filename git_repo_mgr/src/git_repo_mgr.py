#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from urllib.parse import unquote, urlsplit
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from admin_policy import (
    AdminConfig,
    AdminError,
    PolicyStatus,
    RepositoryTarget,
    admin_state_dir,
    append_audit,
    load_admin_config,
    now_text,
    provider_client,
    provider_for_repository,
    read_json,
    write_json,
)


STATE_DIR_NAME = ".git_repo"
MANIFEST_NAME = "git_deps.toml"
RESOLVED_NAME = "resolved.toml"
GRAPH_NAME = "graph.json"
TREE_NAME = "tree.txt"
SCHEMA_VERSION = 1
CHECKOUT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
COMMIT_ID_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")


class RepoMgrError(Exception):
    def __init__(self, code: str, message: str, details: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class Dependency:
    repository: str
    ref: str
    local_path: str = ""
    force_ref: bool = False
    subtree_ref: bool = False


@dataclass(frozen=True)
class Request:
    ref: str
    chain: tuple[str, ...]


@dataclass(frozen=True)
class SyncScope:
    uniform_ref: str | None
    protected: bool = False


@dataclass
class RepositoryNode:
    key: str
    name: str
    repository: str
    ref: str
    commit: str
    checkout: str
    path: Path
    root: bool = False
    local_path: str = ""
    force_ref: bool = False
    subtree_protected: bool = False
    requests: list[Request] = field(default_factory=list)


def run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def git_output(args: list[str], cwd: Path) -> str:
    result = run_git(args, cwd)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RepoMgrError(
            "E_GIT",
            f"git {' '.join(args)} failed in {cwd}",
            (detail,) if detail else (),
        )
    return result.stdout.strip()


def git_success(args: list[str], cwd: Path) -> bool:
    return run_git(args, cwd).returncode == 0


def normalize_repository(repository: str) -> str:
    value = repository.strip().rstrip("/\\")
    parsed = urlsplit(value)
    if parsed.scheme == "file":
        file_path = unquote(parsed.path)
        if re.fullmatch(r"/[A-Za-z]:/.*", file_path):
            file_path = file_path[1:]
        path = Path(file_path)
        if path.is_absolute():
            return f"local:{path.resolve()}".casefold()

    if parsed.scheme in {"ssh", "http", "https", "git"} and parsed.hostname:
        remote_path = parsed.path.strip("/")
        if remote_path.endswith(".git"):
            remote_path = remote_path[:-4]
        return f"remote:{parsed.hostname}/{remote_path}".casefold()

    path = Path(value)
    if path.is_absolute():
        return f"local:{path.resolve()}".casefold()

    scp_style = re.fullmatch(r"(?:[^@/\s]+@)?(?P<host>[^:/\s]+):(?P<path>.+)", value)
    if scp_style is not None:
        host = scp_style.group("host").casefold()
        remote_path = scp_style.group("path").strip("/")
        if remote_path.endswith(".git"):
            remote_path = remote_path[:-4]
        return f"remote:{host}/{remote_path}".casefold()

    if value.endswith(".git"):
        value = value[:-4]

    return f"repository:{value}".casefold()


def is_full_repository(repository: str) -> bool:
    value = repository.strip()
    return "://" in value or value.startswith("git@") or Path(value).is_absolute()


def repository_basename(repository: str) -> str:
    value = repository.strip().rstrip("/\\")
    if value.endswith(".git"):
        value = value[:-4]
    value = value.replace("\\", "/")
    name = value.rsplit("/", maxsplit=1)[-1]
    if not CHECKOUT_NAME_RE.fullmatch(name):
        raise RepoMgrError(
            "E_CHECKOUT_NAME",
            f"repository basename cannot be used as a checkout name: {name}",
            ("add a [[checkout]] entry in the top-level git_deps.toml",),
        )
    return name


def validate_checkout_name(name: object) -> str:
    if not isinstance(name, str) or not CHECKOUT_NAME_RE.fullmatch(name):
        raise RepoMgrError(
            "E_CHECKOUT_NAME",
            "checkout name must contain only letters, digits, '.', '_', or '-'",
        )
    if name in {".", ".."}:
        raise RepoMgrError("E_CHECKOUT_NAME", f"invalid checkout name: {name}")
    return name


def read_toml(path: Path, purpose: str, *, missing_ok: bool = False) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        if missing_ok and not path.is_symlink():
            return {}
        raise RepoMgrError("E_MANIFEST_MISSING", f"{purpose} not found: {path}") from exc
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RepoMgrError("E_TOML", f"failed to read {purpose}: {path}", (str(exc),)) from exc
    if not isinstance(data, dict):
        raise RepoMgrError("E_TOML", f"{purpose} must contain a TOML table: {path}")
    return data


def remote_urls(data: dict[str, Any], path: Path) -> dict[str, str]:
    raw_remotes = data.get("remote", {})
    if raw_remotes is None:
        return {}
    if not isinstance(raw_remotes, dict):
        raise RepoMgrError("E_MANIFEST", f"[remote] must be a table: {path}")

    result: dict[str, str] = {}
    for name, item in raw_remotes.items():
        if not isinstance(name, str) or not isinstance(item, dict):
            raise RepoMgrError("E_MANIFEST", f"invalid remote entry in {path}")
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            raise RepoMgrError("E_MANIFEST", f"remote '{name}' requires a non-empty url: {path}")
        result[name] = url.strip().rstrip("/")
    return result


def resolve_repository(
    item: dict[str, Any],
    remotes: dict[str, str],
    path: Path,
) -> str:
    repository = item.get("repository")
    remote = item.get("remote")
    if not isinstance(repository, str) or not repository.strip():
        raise RepoMgrError("E_MANIFEST", f"dependency requires repository: {path}")
    repository = repository.strip()

    if is_full_repository(repository):
        if remote is not None:
            raise RepoMgrError(
                "E_MANIFEST",
                f"dependency with full repository URL must not set remote: {path}",
            )
        return repository

    if remote is None:
        if len(remotes) == 1:
            remote = next(iter(remotes))
        elif not remotes:
            raise RepoMgrError(
                "E_MANIFEST",
                f"relative repository requires a [remote.*] definition: {path}",
            )
        else:
            raise RepoMgrError(
                "E_MANIFEST",
                f"relative repository requires explicit remote when multiple remotes exist: {path}",
            )
    if not isinstance(remote, str) or remote not in remotes:
        raise RepoMgrError("E_MANIFEST", f"unknown remote '{remote}' in {path}")
    return f"{remotes[remote]}/{repository.lstrip('/')}"


def parse_workspace_sync_ref(data: dict[str, Any], path: Path) -> str | None:
    workspace = data.get("workspace", {})
    if not isinstance(workspace, dict):
        raise RepoMgrError("E_MANIFEST", f"[workspace] must be a table: {path}")
    if "sync_ref" not in workspace:
        return None
    ref = workspace["sync_ref"]
    if not isinstance(ref, str) or not ref.strip() or ref.strip().startswith("-"):
        raise RepoMgrError("E_MANIFEST", f"workspace.sync_ref must be a non-empty ref not starting with '-': {path}")
    return ref.strip()


def parse_dependencies(data: dict[str, Any], path: Path) -> tuple[Dependency, ...]:
    remotes = remote_urls(data, path)
    raw_dependencies = data.get("dependency", [])
    if not isinstance(raw_dependencies, list):
        raise RepoMgrError("E_MANIFEST", f"[[dependency]] entries must be an array: {path}")

    result: list[Dependency] = []
    for item in raw_dependencies:
        if not isinstance(item, dict):
            raise RepoMgrError("E_MANIFEST", f"invalid [[dependency]] entry: {path}")
        ref = item.get("ref")
        if not isinstance(ref, str) or not ref.strip():
            raise RepoMgrError("E_MANIFEST", f"dependency requires ref: {path}")
        local_path = item.get("local_path", "")
        force_ref = item.get("force_ref", False)
        if not isinstance(local_path, str) or not isinstance(force_ref, bool):
            raise RepoMgrError("E_MANIFEST", f"local_path must be a string and force_ref a boolean: {path}")
        subtree_ref = item.get("subtree_ref", False)
        if not isinstance(subtree_ref, bool):
            raise RepoMgrError("E_MANIFEST", f"subtree_ref must be a boolean: {path}")
        result.append(Dependency(resolve_repository(item, remotes, path), ref.strip(),
                                 local_path.strip(), force_ref, subtree_ref))
    return tuple(result)


def parse_checkout_overrides(data: dict[str, Any], path: Path) -> dict[str, str]:
    remotes = remote_urls(data, path)
    raw_overrides = data.get("checkout", [])
    if not isinstance(raw_overrides, list):
        raise RepoMgrError("E_MANIFEST", f"[[checkout]] entries must be an array: {path}")

    result: dict[str, str] = {}
    for item in raw_overrides:
        if not isinstance(item, dict):
            raise RepoMgrError("E_MANIFEST", f"invalid [[checkout]] entry: {path}")
        repository = resolve_repository(item, remotes, path)
        name = validate_checkout_name(item.get("name"))
        key = normalize_repository(repository)
        previous = result.get(key)
        if previous is not None and previous != name:
            raise RepoMgrError(
                "E_CHECKOUT_OVERRIDE",
                f"repository has conflicting checkout names: {repository}",
                (f"first: {previous}", f"second: {name}"),
            )
        result[key] = name
    return result


def ensure_git_repository(path: Path) -> Path:
    result = run_git(["rev-parse", "--show-toplevel"], path)
    if result.returncode != 0:
        raise RepoMgrError("E_NOT_GIT", f"not a Git repository: {path}")
    return Path(result.stdout.strip()).resolve()


def workspace_directory(path: Path) -> Path:
    path = path.resolve()
    if not path.is_dir():
        raise RepoMgrError("E_WORKSPACE", f"workspace directory not found: {path}")
    return path


def locate_workspace(workspace_root_arg: str | None, start: Path | None = None) -> tuple[Path, str]:
    if workspace_root_arg is not None:
        return workspace_directory(Path(workspace_root_arg)), "--workspace"
    current = (start or Path.cwd()).resolve()
    ancestors = (current, *current.parents)
    for relative, source in ((Path(".git_repo") / RESOLVED_NAME, ".git_repo/resolved.toml"),
                             (Path(MANIFEST_NAME), MANIFEST_NAME)):
        matches = [candidate for candidate in ancestors if (candidate / relative).is_file()]
        if len(matches) > 1:
            raise RepoMgrError("E_WORKSPACE_AMBIGUOUS", f"multiple {source} ancestors; specify --workspace <directory>",
                               tuple(f"candidate: {p} ({source})" for p in matches))
        if matches:
            return matches[0], source
    raise RepoMgrError("E_WORKSPACE_NOT_FOUND", f"no workspace found above {current}; specify --workspace <directory>")


def is_git_root(path: Path) -> bool:
    result = run_git(["rev-parse", "--show-toplevel"], path)
    return result.returncode == 0 and Path(result.stdout.strip()).resolve() == path.resolve()


def state_top_is_git(top: Path, workspace: dict[str, Any]) -> bool:
    expected = workspace.get("top_is_git", bool(workspace.get("top_repository")))
    if not isinstance(expected, bool) or expected != is_git_root(top):
        raise RepoMgrError("E_WORKSPACE_KIND", "top Git identity changed; run sync to refresh workspace state")
    return expected


def repository_origin(path: Path) -> str:
    origin = git_output(["config", "--get", "remote.origin.url"], path)
    if not origin:
        raise RepoMgrError("E_ORIGIN", f"repository has no remote.origin.url: {path}")
    return origin


def repository_commit(path: Path) -> str:
    return git_output(["rev-parse", "HEAD"], path)


def is_dirty(path: Path, ignored_untracked: tuple[str, ...] = ()) -> bool:
    return bool(repository_changes(path, ignored_untracked))


def repository_changes(path: Path, ignored_untracked: tuple[str, ...] = ()) -> list[str]:
    result = run_git(["-c", "core.quotepath=false", "status", "--porcelain"], path)
    if result.returncode:
        raise RepoMgrError("E_GIT", result.stderr.strip() or "git status failed")
    changes = []
    # Preserve porcelain's leading space (the index/worktree status columns).
    lines = result.stdout.splitlines()
    for line in lines:
        if not line.startswith("?? "):
            changes.append(line)
            continue
        name = line[3:].replace("\\", "/")
        if not any(name == prefix.rstrip("/") or name.startswith(prefix) for prefix in ignored_untracked):
            changes.append(line)
    return changes


def is_top_dirty(top: Path) -> bool:
    return is_dirty(top, ("import/", ".git_repo/"))


def checkout_commit(path: Path, commit: str) -> str:
    git_output(["checkout", "--detach", commit], path)
    return repository_commit(path)


def resolve_ref(path: Path, ref: str) -> str:
    fetch_result = run_git(["fetch", "--", "origin", ref], path)
    if fetch_result.returncode == 0:
        result = run_git(["rev-parse", "--verify", "FETCH_HEAD^{commit}"], path)
        if result.returncode == 0:
            return result.stdout.strip()
    raise RepoMgrError(
        "E_REF_NOT_FOUND",
        f"cannot resolve ref '{ref}' in {path}",
    )


def matching_remote_refs(path: Path, repository: str, branch: str, tag: str) -> set[str]:
    output = git_output(["ls-remote", "--refs", "--", repository, branch, tag], path)
    return {line.partition("\t")[2] for line in output.splitlines()} & {branch, tag}


def resolve_flat_ref(path: Path, ref: str) -> str:
    if COMMIT_ID_RE.fullmatch(ref):
        commit = resolve_ref(path, ref)
        if commit.lower() != ref.lower():
            raise RepoMgrError("E_FLAT", f"commit mismatch while syncing {path}: {ref} resolved to {commit}")
        return commit
    if ref.startswith(("refs/heads/", "refs/tags/")):
        if not git_success(["check-ref-format", ref], path):
            raise RepoMgrError("E_REF_NOT_FOUND", f"invalid Flat ref '{ref}' in {path}")
        return resolve_ref(path, ref)
    branch, tag = f"refs/heads/{ref}", f"refs/tags/{ref}"
    matches = matching_remote_refs(path, "origin", branch, tag)
    if len(matches) > 1:
        raise RepoMgrError(
            "E_REF_KIND", f"ref '{ref}' matches a branch and a tag in {path}",
            (f"use '{branch}' or '{tag}' in the Flat manifest",),
        )
    if not matches:
        raise RepoMgrError("E_REF_NOT_FOUND", f"cannot resolve ref '{ref}' in {path}")
    return resolve_ref(path, next(iter(matches)))


def remote_manifest(repository: str, ref: str) -> tuple[str, dict[str, Any]]:
    # A temporary bare repository keeps all fetches away from the local debug checkout.
    with tempfile.TemporaryDirectory(prefix="git_repo_manifest_") as directory:
        cache = Path(directory)
        git_output(["init", "--bare"], cache)
        git_output(["fetch", "--depth", "1", "--", repository, ref], cache)
        commit = git_output(["rev-parse", "FETCH_HEAD^{commit}"], cache)
        if not git_output(["ls-tree", "--name-only", commit, "--", MANIFEST_NAME], cache):
            return commit, {}
        text = git_output(["show", f"{commit}:{MANIFEST_NAME}"], cache)
        try:
            return commit, tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise RepoMgrError("E_TOML", f"invalid remote manifest: {repository}@{ref}", (str(exc),)) from exc


def reject_linked_operations(top: Path, state: dict[str, Any]) -> None:
    for item in state["repositories"]:
        path = top / item["checkout"]
        if item.get("local_path") or path.is_symlink() or path.resolve() != path.absolute():
            raise RepoMgrError("E_LOCAL_LINK", f"operation requires managed checkouts, not local links: {path}")


def materialize_repository(path: Path, repository: str, ref: str, shallow: bool, *, flat: bool = False) -> str:
    resolve = resolve_flat_ref if flat else resolve_ref
    if path.resolve() != path.absolute():
        raise RepoMgrError("E_LOCAL_LINK", f"refusing to update linked checkout: {path}")
    if path.exists():
        if not path.is_dir():
            raise RepoMgrError("E_CHECKOUT_PATH", f"checkout path is not a directory: {path}")
        ensure_git_repository(path)
        origin = repository_origin(path)
        if normalize_repository(origin) != normalize_repository(repository):
            raise RepoMgrError(
                "E_ORIGIN_CONFLICT",
                f"checkout path belongs to a different repository: {path}",
                (f"existing: {origin}", f"requested: {repository}"),
            )
        if is_dirty(path):
            raise RepoMgrError("E_DIRTY", f"refusing to update dirty checkout: {path}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        clone_args = ["clone", "--no-checkout"]
        if shallow:
            clone_args.extend(("--depth", "1"))
        # Publish a new checkout only after its requested ref has resolved.
        with tempfile.TemporaryDirectory(prefix=".git_repo_clone_", dir=path.parent) as directory:
            staging = Path(directory) / path.name
            clone_args.extend(("--", repository, str(staging)))
            result = run_git(clone_args, path.parent)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout).strip()
                raise RepoMgrError(
                    "E_CLONE",
                    f"failed to clone repository: {repository}",
                    (detail,) if detail else (),
                )
            commit = checkout_commit(staging, resolve(staging, ref))
            staging.rename(path)
            return commit

    commit = resolve(path, ref)
    return checkout_commit(path, commit)


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def state_dir(top: Path) -> Path:
    return top / STATE_DIR_NAME


def relative_checkout(top: Path, path: Path) -> str:
    return "." if path == top else path.relative_to(top).as_posix()


class WorkspaceResolver:
    def __init__(self, top: Path, shallow: bool, uniform_ref: str | None = None) -> None:
        self.top = workspace_directory(top)
        self.top_is_git = is_git_root(self.top)
        self.shallow = shallow
        self.uniform_ref = uniform_ref
        self.nodes: dict[str, RepositoryNode] = {}
        self.node_order: list[str] = []
        self.edges: dict[tuple[str, str], None] = {}
        self.manifests: dict[str, dict[str, Any]] = {}
        self.expanded: set[tuple[str, SyncScope]] = set()
        self.checkout_names: dict[str, str] = {}
        self.root_key = ""
        self.overrides: dict[str, str] = {}
        self.local_paths: dict[str, Path] = {}
        self.forced_refs: dict[str, str] = {}

    def resolve(self) -> None:
        top_manifest_path = self.top / MANIFEST_NAME
        top_manifest = read_toml(top_manifest_path, MANIFEST_NAME)
        manifest_ref = parse_workspace_sync_ref(top_manifest, top_manifest_path)
        scope = SyncScope(self.uniform_ref if self.uniform_ref is not None else manifest_ref)
        self.overrides = parse_checkout_overrides(top_manifest, top_manifest_path)
        # Collect all top-level overrides before walking any indirect dependency.
        for dep in parse_dependencies(top_manifest, top_manifest_path):
            key = normalize_repository(dep.repository)
            if dep.force_ref and scope.uniform_ref is None:
                if key in self.forced_refs and self.forced_refs[key] != dep.ref:
                    raise RepoMgrError("E_REF_CONFLICT", f"conflicting force_ref declarations: {dep.repository}")
                self.forced_refs[key] = dep.ref
            if dep.local_path:
                target = Path(dep.local_path)
                if not target.is_absolute():
                    target = self.top / target
                target = target.resolve()
                if key in self.local_paths and self.local_paths[key] != target:
                    raise RepoMgrError("E_LOCAL_PATH", f"conflicting local_path declarations: {dep.repository}")
                if not target.is_dir() or not is_git_root(target):
                    raise RepoMgrError("E_LOCAL_PATH", f"local_path must be a Git checkout root: {target}")
                if normalize_repository(repository_origin(target)) != key:
                    raise RepoMgrError("E_ORIGIN_CONFLICT", f"local_path origin differs from repository: {target}")
                if target == self.top or target in self.top.parents or target.is_relative_to(self.top / "import"):
                    raise RepoMgrError("E_LOCAL_PATH", f"unsafe local_path target: {target}")
                self.local_paths[key] = target
                path = self.top / "import" / self._checkout_name(key, dep.repository)
                self._check_link(path, target)

        root_repository = repository_origin(self.top) if self.top_is_git else ""
        self.root_key = normalize_repository(root_repository) if self.top_is_git else f"workspace:{self.top.as_posix()}"
        root_node = RepositoryNode(
            key=self.root_key,
            name=self.top.name,
            repository=root_repository,
            ref="HEAD" if self.top_is_git else "",
            commit=repository_commit(self.top) if self.top_is_git else "",
            checkout=".",
            path=self.top,
            root=True,
        )
        self.nodes[self.root_key] = root_node
        self.node_order.append(self.root_key)
        self._walk(root_node, top_manifest, (self.root_key,), (root_node.name,), scope)

    def _walk(
        self,
        parent: RepositoryNode,
        manifest: dict[str, Any],
        stack: tuple[str, ...],
        chain: tuple[str, ...],
        scope: SyncScope,
    ) -> None:
        for dependency in parse_dependencies(manifest, parent.path / MANIFEST_NAME):
            key = normalize_repository(dependency.repository)
            effective_ref = dependency.ref
            if not dependency.subtree_ref:
                if scope.uniform_ref is not None:
                    effective_ref = scope.uniform_ref
                elif not scope.protected:
                    effective_ref = self.forced_refs.get(key, dependency.ref)
            existing = self.nodes.get(key)
            target_name = existing.name if existing is not None else self._checkout_name(key, dependency.repository)
            request_chain = (*chain, target_name)

            if key in stack:
                cycle_start = stack.index(key)
                cycle_names = [self.nodes[item].name for item in stack[cycle_start:]]
                cycle_names.append(target_name)
                raise RepoMgrError(
                    "E_DEPENDENCY_CYCLE",
                    "circular Git dependency detected",
                    (
                        f"cycle: {' -> '.join(cycle_names)}",
                        "dependency tree:",
                        *self._tree_lines_for_chain(request_chain, "CYCLE"),
                    ),
                )

            if existing is not None:
                previous = existing.requests[0]
                if existing.ref != effective_ref:
                    raise RepoMgrError(
                        "E_REF_CONFLICT",
                        "one repository requires multiple refs",
                        (
                            f"repository: {dependency.repository}",
                            "conflicting requests:",
                            f"  {' -> '.join(previous.chain)}  ref: {previous.ref} (effective: {existing.ref})",
                            f"  {' -> '.join(request_chain)}  ref: {dependency.ref} (effective: {effective_ref})",
                            "resolution: align the ref values in the relevant git_deps.toml files",
                        ),
                    )
                existing.requests.append(Request(dependency.ref, request_chain))
                self._expand(parent, existing, stack, request_chain, scope, subtree_root=dependency.subtree_ref)
                continue

            checkout = self._checkout_name(key, dependency.repository)
            path = self.top / "import" / checkout
            local = self.local_paths.get(key)
            if local is not None:
                self._check_link(path, local)
                commit, child_manifest = remote_manifest(dependency.repository, effective_ref)
                if not path.is_symlink():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        path.symlink_to(local, target_is_directory=True)
                    except OSError as exc:
                        raise RepoMgrError("E_LOCAL_LINK", f"cannot create directory symlink: {path}",
                                           (str(exc), "Windows requires Developer Mode or symlink privileges.")) from exc
            else:
                commit = materialize_repository(path, dependency.repository, effective_ref, self.shallow)
                child_manifest = read_toml(path / MANIFEST_NAME, MANIFEST_NAME, missing_ok=True)
            node = RepositoryNode(
                key=key,
                name=checkout,
                repository=dependency.repository,
                ref=effective_ref,
                commit=commit,
                checkout=relative_checkout(self.top, path),
                path=path,
                local_path=str(local) if local is not None else "",
                force_ref=not scope.protected and not dependency.subtree_ref and key in self.forced_refs,
                requests=[Request(dependency.ref, request_chain)],
            )
            self.nodes[key] = node
            self.node_order.append(key)
            self.checkout_names[checkout] = key
            self.manifests[key] = child_manifest
            self._expand(parent, node, stack, request_chain, scope, subtree_root=dependency.subtree_ref)

    def _expand(
        self,
        parent: RepositoryNode,
        node: RepositoryNode,
        stack: tuple[str, ...],
        chain: tuple[str, ...],
        scope: SyncScope,
        *,
        subtree_root: bool,
    ) -> None:
        manifest = self.manifests[node.key]
        manifest_path = node.path / MANIFEST_NAME
        if subtree_root:
            scope = SyncScope(parse_workspace_sync_ref(manifest, manifest_path), protected=True)
        else:
            workspace = manifest.get("workspace")
            if isinstance(workspace, dict) and "sync_ref" in workspace:
                raise RepoMgrError(
                    "E_MANIFEST",
                    "workspace.sync_ref is only allowed at a workspace root or a subtree_ref entry",
                    (
                        f"dependency: {' -> '.join(chain)}",
                        f"manifest: {manifest_path} @ {node.ref}",
                    ),
                )
        self.edges[parent.key, node.key] = None
        if scope.protected:
            node.subtree_protected = True
        # A shared checkout can inherit a different ref policy on another path.
        context = (node.key, scope)
        if context not in self.expanded:
            self.expanded.add(context)
            self._walk(node, manifest, (*stack, node.key), chain, scope)

    def _check_link(self, path: Path, target: Path) -> None:
        if path.parent.resolve() != path.parent.absolute():
            raise RepoMgrError("E_LOCAL_LINK", f"import directory must not be a link: {path.parent}")
        if path.is_symlink():
            if not path.exists() or path.resolve() != target:
                raise RepoMgrError("E_LOCAL_LINK", f"existing link has a different or missing target: {path}")
        elif os.path.lexists(path):
            raise RepoMgrError("E_LOCAL_LINK", f"checkout already exists; move it aside manually before linking: {path}")

    def _checkout_name(self, key: str, repository: str) -> str:
        name = self.overrides.get(key, repository_basename(repository))
        previous_key = self.checkout_names.get(name)
        if previous_key is not None and previous_key != key:
            previous = self.nodes[previous_key]
            raise RepoMgrError(
                "E_CHECKOUT_NAME_CONFLICT",
                f"flat checkout name collision: {name}",
                (
                    f"existing repository: {previous.repository}",
                    f"requested repository: {repository}",
                    "add a unique [[checkout]] name in the top-level git_deps.toml",
                ),
            )
        return name

    def _tree_lines_for_chain(self, chain: tuple[str, ...], marker: str) -> tuple[str, ...]:
        lines: list[str] = []
        for index, name in enumerate(chain):
            prefix = "  " * index
            suffix = f" [{marker}]" if index == len(chain) - 1 else ""
            lines.append(f"{prefix}{name}{suffix}")
        return tuple(lines)

    def tree_text(self) -> str:
        children: dict[str, list[str]] = {key: [] for key in self.nodes}
        for parent, child in self.edges:
            children[parent].append(child)

        lines = [self.nodes[self.root_key].name]
        visited = {self.root_key}

        def append_children(parent: str, prefix: str) -> None:
            items = children[parent]
            for index, child in enumerate(items):
                last = index == len(items) - 1
                connector = "└── " if last else "├── "
                node = self.nodes[child]
                shared = child in visited
                suffix = " [shared]" if shared else ""
                if node.force_ref:
                    suffix += f" [force_ref: requested={','.join(dict.fromkeys(r.ref for r in node.requests))} -> {node.ref}]"
                if node.local_path:
                    suffix += f" [local_path: {node.local_path}]"
                if node.subtree_protected:
                    suffix += f" [subtree: {node.ref}]"
                lines.append(f"{prefix}{connector}{node.name}{suffix}")
                if not shared:
                    visited.add(child)
                    append_children(child, prefix + ("    " if last else "│   "))

        append_children(self.root_key, "")
        return "\n".join(lines) + "\n"

    def state(self) -> dict[str, Any]:
        root = self.nodes[self.root_key]
        repositories = []
        for key in self.node_order:
            if key == self.root_key:
                continue
            node = self.nodes[key]
            repositories.append(
                {
                    "name": node.name,
                    "repository": node.repository,
                    "ref": node.ref,
                    "commit": node.commit,
                    "checkout": node.checkout,
                    "local_path": node.local_path,
                    "force_ref": node.force_ref,
                    "subtree_protected": node.subtree_protected,
                    "requested_refs": list(dict.fromkeys(r.ref for r in node.requests)),
                }
            )
        return {
            "workspace": {
                "schema_version": SCHEMA_VERSION,
                "top_name": root.name,
                "top_repository": root.repository,
                "top_commit": root.commit,
                "top_is_git": self.top_is_git,
            },
            "repositories": repositories,
        }

    def graph(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "root": self.root_key,
            "nodes": [
                {
                    "name": self.nodes[key].name,
                    "repository": self.nodes[key].repository,
                    "ref": self.nodes[key].ref,
                    "commit": self.nodes[key].commit,
                    "git_root": self.nodes[key].checkout,
                    "root": self.nodes[key].root,
                    "local_path": self.nodes[key].local_path,
                    "force_ref": self.nodes[key].force_ref,
                    "subtree_protected": self.nodes[key].subtree_protected,
                    "requests": [{"ref": r.ref, "chain": list(r.chain)} for r in self.nodes[key].requests],
                }
                for key in self.node_order
            ],
            "edges": [
                {"from": parent, "to": child}
                for parent, child in self.edges
            ],
        }


def workspace_toml_lines(workspace: dict[str, Any]) -> list[str]:
    return [
        "[workspace]",
        f"schema_version = {workspace['schema_version']}",
        f"top_name = {toml_string(workspace['top_name'])}",
        f"top_repository = {toml_string(workspace['top_repository'])}",
        f"top_commit = {toml_string(workspace['top_commit'])}",
        f"top_is_git = {str(workspace.get('top_is_git', bool(workspace['top_repository']))).lower()}",
    ]


def state_to_toml(state: dict[str, Any], *, tree_state: bool = False) -> str:
    lines = workspace_toml_lines(state["workspace"])
    if tree_state:
        lines.append('sync_mode = "tree"')
    lines.append("")
    for repository in state["repositories"]:
        lines.extend(
            (
                "[[repository]]",
                f"name = {toml_string(repository['name'])}",
                f"repository = {toml_string(repository['repository'])}",
                f"ref = {toml_string(repository['ref'])}",
                f"commit = {toml_string(repository['commit'])}",
                f"checkout = {toml_string(repository['checkout'])}",
                f"local_path = {toml_string(repository.get('local_path', ''))}",
                f"force_ref = {str(repository.get('force_ref', False)).lower()}",
                f"requested_refs = {json.dumps(repository.get('requested_refs', []))}",
            )
        )
        if tree_state and repository.get("subtree_protected"):
            lines.append("subtree_protected = true")
        lines.append("")
    return "\n".join(lines)


def flat_commit_metadata(top: Path, item: dict[str, Any]) -> list[str]:
    path = top / item["checkout"]
    commit_log, author, committed_at = git_output(
        ["show", "-s", "--no-notes", "--no-show-signature", "--format=%s%x00%an%x00%cI", item["commit"], "--"],
        path,
    ).split("\0")
    lines = [
        f"metadata.resolved_from  = {toml_string(item['ref'])}",
        f"metadata.original_refs  = {json.dumps(item.get('requested_refs', []), ensure_ascii=False)}",
        f"metadata.checkout       = {toml_string(item['checkout'])}",
        f"metadata.commit_log     = {toml_string(commit_log)}",
        f"metadata.author         = {toml_string(author)}",
        f"metadata.committed_at   = {toml_string(committed_at)}",
    ]
    if item.get("force_ref"):
        lines.append("metadata.force_ref      = true")
    return lines


def flat_to_toml(top: Path, state: dict[str, Any], *, verbose: bool = False) -> str:
    repositories = state["repositories"]
    parts = [item["repository"].rpartition("/") for item in repositories]
    prefixes = Counter(
        prefix for prefix, sep, name in parts
        if sep and name and not prefix.endswith(("/", ":")) and is_full_repository(prefix)
    )
    common_prefixes = (prefix for prefix in sorted(prefixes) if prefixes[prefix] > 1)
    remotes = {prefix: f"r{index}" for index, prefix in enumerate(common_prefixes, 1)}

    lines = [*workspace_toml_lines(state["workspace"]), ""]
    for prefix, remote in remotes.items():
        lines.extend((f"[remote.{remote}]", f"url = {toml_string(prefix)}", ""))
    for item, (prefix, _, relative) in zip(repositories, parts):
        remote = remotes.get(prefix) if relative else None
        repository = relative if remote is not None else item["repository"]
        lines.extend((
            "[[repository]]",
            f"repository = {toml_string(repository)}",
            f"ref        = {toml_string(item['commit'])}",
        ))
        if remote is not None and len(remotes) > 1:
            lines.append(f"remote     = {toml_string(remote)}")
        try:
            default_name = repository_basename(item["repository"])
        except RepoMgrError:
            default_name = None
        if item["name"] != default_name:
            lines.append(f"name       = {toml_string(item['name'])}")
        if verbose:
            lines.extend(flat_commit_metadata(top, item))
        lines.append("")
    return "\n".join(lines)


def write_workspace_state(top: Path, resolver: WorkspaceResolver) -> None:
    output_dir = state_dir(top)
    output_dir.mkdir(parents=True, exist_ok=True)
    state = resolver.state()
    (output_dir / RESOLVED_NAME).write_text(
        state_to_toml(state, tree_state=True), encoding="utf-8",
    )
    (output_dir / GRAPH_NAME).write_text(
        json.dumps(resolver.graph(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (output_dir / TREE_NAME).write_text(resolver.tree_text(), encoding="utf-8")


def load_resolved(top: Path) -> dict[str, Any]:
    path = state_dir(top) / RESOLVED_NAME
    data = read_toml(path, RESOLVED_NAME)
    workspace = data.get("workspace")
    repositories = data.get("repository", [])
    if not isinstance(workspace, dict) or not isinstance(repositories, list):
        raise RepoMgrError("E_RESOLVED", f"invalid resolved state: {path}")
    required_workspace = ("top_name", "top_repository", "top_commit")
    if any(not isinstance(workspace.get(key), str) for key in required_workspace):
        raise RepoMgrError("E_RESOLVED", f"invalid workspace section: {path}")
    for item in repositories:
        if not isinstance(item, dict):
            raise RepoMgrError("E_RESOLVED", f"invalid repository entry: {path}")
        required = ("name", "repository", "ref", "commit", "checkout")
        if any(not isinstance(item.get(key), str) for key in required):
            raise RepoMgrError("E_RESOLVED", f"invalid repository entry: {path}")
        if not isinstance(item.get("subtree_protected", False), bool):
            raise RepoMgrError("E_RESOLVED", f"subtree_protected must be a boolean: {path}")
    return {"workspace": workspace, "repositories": repositories}


def state_entries(top: Path, state: dict[str, Any]) -> list[tuple[str, Path]]:
    repositories = [item for item in state["repositories"] if not item.get("subtree_protected")]
    reject_linked_operations(top, {"repositories": repositories})
    entries = [(str(state["workspace"]["top_name"]), top)] if state_top_is_git(top, state["workspace"]) else []
    for item in repositories:
        checkout = Path(str(item["checkout"]))
        if checkout.is_absolute() or ".." in checkout.parts:
            raise RepoMgrError("E_RESOLVED", f"invalid checkout path in resolved state: {checkout}")
        entries.append((str(item["name"]), (top / checkout).resolve()))
    return entries


def state_records(top: Path, state: dict[str, Any]) -> list[dict[str, str | Path]]:
    workspace = state["workspace"]
    records: list[dict[str, str | Path]] = [
        {
            "name": str(workspace["top_name"]),
            "repository": str(workspace["top_repository"]),
            "ref": "HEAD",
            "commit": str(workspace["top_commit"]),
            "checkout": ".",
            "path": top,
        }
    ]
    if not state_top_is_git(top, workspace):
        records = []
    for item in state["repositories"]:
        records.append(
            {
                "name": str(item["name"]),
                "repository": str(item["repository"]),
                "ref": str(item["ref"]),
                "commit": str(item["commit"]),
                "checkout": str(item["checkout"]),
                "path": (top / str(item["checkout"])).resolve(),
                "local_path": item.get("local_path", ""),
                "force_ref": item.get("force_ref", False),
                "subtree_protected": item.get("subtree_protected", False),
                "requested_refs": item.get("requested_refs", []),
            }
        )
    return records


def command_template(output_arg: str) -> int:
    output = Path(output_arg).resolve()
    content = '''# Declare this repository's direct dependencies only.
# Uncomment and edit the examples before syncing.
# With no dependencies, this repository is a leaf node.

# Prefer per-dependency refs. Avoid workspace.sync_ref and subtree_ref
# unless you understand the full dependency resolution process.

# [remote.company]
# url = "https://git.example.com/team"

# [[dependency]]
# repository = "common_ip.git"
# ref = "main"

# [[dependency]]
# repository = "https://git.example.com/other/subsys.git"
# ref = "v1.0.0"

# ref supports branch, tag, or commit ID.
# One remote: dependency.remote is optional.
# Multiple remotes: relative repository entries require remote = "company".
# Checkout defaults to import/<repository basename>/.
'''
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            stream.write(content)
    except FileExistsError as exc:
        raise RepoMgrError("E_OUTPUT_EXISTS", f"refusing to overwrite: {output}") from exc
    except OSError as exc:
        raise RepoMgrError("E_OUTPUT", f"failed to write template: {output}", (str(exc),)) from exc
    print(f"template: {output}")
    return 0


def command_sync(workspace_root_arg: str, shallow: bool, ref: str | None = None) -> int:
    if ref is not None:
        ref = ref.strip()
        if not ref or ref.startswith("-"):
            raise RepoMgrError("E_REF_NOT_FOUND", "sync --ref requires a branch or tag")
    resolver = WorkspaceResolver(Path(workspace_root_arg).resolve(), shallow, ref)
    resolver.resolve()
    write_workspace_state(resolver.top, resolver)
    print(f"synced {len(resolver.node_order) - 1} imported repository(s)")
    print(f"tree: {state_dir(resolver.top) / TREE_NAME}")
    return 0


def command_export_flat(workspace_root_arg: str, output_arg: str, verbose: bool = False) -> int:
    top = workspace_directory(Path(workspace_root_arg).resolve())
    state = load_resolved(top)
    reject_linked_operations(top, state)
    output = Path(output_arg)
    if not output.is_absolute():
        output = top / output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(flat_to_toml(top, state, verbose=verbose), encoding="utf-8")
    print(f"generated flat snapshot: {output}")
    return 0


def command_graph(workspace_root_arg: str, output_format: str) -> int:
    top = workspace_directory(Path(workspace_root_arg).resolve())
    if output_format == "tree":
        path = state_dir(top) / TREE_NAME
        try:
            print(path.read_text(encoding="utf-8"), end="")
        except OSError as exc:
            raise RepoMgrError("E_STATE", f"tree state not found: {path}") from exc
        return 0
    path = state_dir(top) / GRAPH_NAME
    try:
        print(path.read_text(encoding="utf-8"), end="")
    except OSError as exc:
        raise RepoMgrError("E_STATE", f"graph state not found: {path}") from exc
    return 0


def command_status(workspace_root_arg: str) -> int:
    top = workspace_directory(Path(workspace_root_arg).resolve())
    state = load_resolved(top)
    expected_origin = str(state["workspace"]["top_repository"])
    actual_origin = repository_origin(top) if state_top_is_git(top, state["workspace"]) else ""
    if actual_origin and normalize_repository(actual_origin) != normalize_repository(expected_origin):
        raise RepoMgrError("E_ORIGIN_CONFLICT", "top repository does not match resolved state")

    rows = []
    details = []
    counts = dict.fromkeys(("CLEAN", "DIRTY", "MISSING", "ERROR"), 0)
    for record in state_records(top, state):
        path = record["path"]
        name = top.name if record["checkout"] == "." else str(record["checkout"]).replace("\\", "/")
        branch, commit, status = "\u2014", "\u2014", "CLEAN"
        extra = []
        logical_path = top / str(record["checkout"])
        if not path.is_dir():
            status = "MISSING"
            extra = [f"Expected: {record['repository']}", f"Ref: {record['ref']}",
                     'Run "HW Tool: Sync Git Repositories..." to create it.',
                     "CLI: git_repo_mgr sync"]
        else:
            try:
                if record.get("local_path") and (not logical_path.is_symlink() or logical_path.resolve() != Path(str(record["local_path"]))):
                    raise RepoMgrError("E_LOCAL_LINK", "local link no longer matches resolved state; run sync")
                if not is_git_root(path):
                    raise RepoMgrError("E_GIT", "checkout is not a Git repository root")
                head = repository_commit(path)
                commit = head[:7]
                branch = run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], path).stdout.strip()
                if not branch:
                    tag = run_git(["describe", "--tags", "--exact-match", "HEAD"], path).stdout.strip()
                    branch = tag or (str(record["ref"]) if head == record["commit"] else "detached")
                extra = repository_changes(path, ("import/", ".git_repo/") if path == top else ())
                if extra:
                    status = "DIRTY"
            except RepoMgrError as exc:
                status = "ERROR"
                extra = [exc.message]
        if record.get("force_ref"):
            extra.append(f"force_ref: requested={','.join(record.get('requested_refs', []))} -> {record['ref']}")
        if record.get("subtree_protected"):
            extra.append(f"Subtree protected: {record['ref']}")
        if record.get("local_path"):
            extra.append(f"local_path: {record['local_path']}")
            extra.append(f"Integration ref: {record['ref']} {record['commit']} (source HEAD shown above)")
        rows.append((name, branch, commit, status))
        counts[status] += 1
        if extra:
            details.append((status, name, extra))

    headers = ("Repository", "Branch / Ref", "Commit", "Status")
    widths = [max(len(row[i]) for row in [headers, *rows]) for i in range(4)]
    def table_row(row: tuple[str, ...]) -> str:
        return "   ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()

    print(f"Git Repository Status\nWorkspace: {top.as_posix()}\n")
    print(table_row(headers))
    print("\u2500" * (sum(widths) + 9))
    for row in rows:
        print(table_row(row))
    summary = [f"{len(rows)} repositories", *(f"{counts[s]} {s.lower()}" for s in ("CLEAN", "DIRTY", "MISSING"))]
    if counts["ERROR"]:
        summary.append(f"{counts['ERROR']} error")
    print("\nSummary: " + " \u00b7 ".join(summary))
    for status, name, extra in details:
        print(f"\n{status:<7} {name}")
        for line in extra:
            print(f"        {line}")
    return 1 if any(counts[s] for s in ("DIRTY", "MISSING", "ERROR")) else 0


def command_forall(
    workspace_root_arg: str,
    command: str,
    projects: list[str],
    fail_fast: bool,
    dry_run: bool,
) -> int:
    top = workspace_directory(Path(workspace_root_arg).resolve())
    state = load_resolved(top)
    records = state_records(top, state)
    record_map = {str(record["name"]): record for record in records}
    unknown = [name for name in projects if name not in record_map]
    if unknown:
        raise RepoMgrError(
            "E_PROJECT",
            f"unknown project name: {unknown[0]}",
            (f"available: {', '.join(record_map)}",),
        )
    selected = set(projects)
    for name in projects:
        if record_map[name].get("subtree_protected"):
            raise RepoMgrError("E_SUBTREE_PROTECTED", f"project belongs to a protected subtree: {name}")
    targets = [record for record in records if not record.get("subtree_protected")
               and (not selected or record["name"] in selected)]
    reject_linked_operations(top, {"repositories": targets})
    failures = 0

    for record in targets:
        name = str(record["name"])
        path = record["path"]
        if not isinstance(path, Path) or not path.is_dir():
            print(f"[missing] {name}: {path}", file=sys.stderr)
            failures += 1
            if fail_fast:
                break
            continue
        checkout = str(record["checkout"])
        if dry_run:
            print(f"[plan] {name} ({checkout}): {command}")
            continue

        env = os.environ.copy()
        env.update(
            {
                "GIT_REPO_MGR_TOP": str(top),
                "GIT_REPO_MGR_NAME": name,
                "GIT_REPO_MGR_PATH": checkout,
                "REPO_PROJECT": name,
                "REPO_PATH": checkout,
                "REPO_REMOTE": str(record["repository"]),
                "REPO_LREV": repository_commit(path),
                "REPO_RREV": str(record["ref"]),
            }
        )
        result = subprocess.run(
            command,
            cwd=path,
            env=env,
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        print(f"==> {name} ({checkout})")
        if result.stdout:
            print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
        if result.stderr:
            print(result.stderr, end="" if result.stderr.endswith("\n") else "\n", file=sys.stderr)
        if result.returncode != 0:
            print(f"[failed] {name}: exit {result.returncode}", file=sys.stderr)
            failures += 1
            if fail_fast:
                break
    return 1 if failures else 0


def fetch_branch_checkout(path: Path, ref: str) -> str:
    git_output(["fetch", "--tags", "origin"], path)
    remote_branch = f"refs/remotes/origin/{ref}"
    if git_success(["show-ref", "--verify", "--quiet", remote_branch], path):
        git_output(["checkout", "-B", ref, f"origin/{ref}"], path)
        return repository_commit(path)
    return checkout_commit(path, resolve_ref(path, ref))


def command_switch(workspace_root_arg: str, ref: str, dry_run: bool) -> int:
    top = workspace_directory(Path(workspace_root_arg).resolve())
    state = load_resolved(top)
    entries = state_entries(top, state)
    for name, path in entries:
        if not path.is_dir():
            raise RepoMgrError("E_CHECKOUT_MISSING", f"checkout is missing: {name}: {path}")
        if is_top_dirty(path) if path == top else is_dirty(path):
            raise RepoMgrError("E_DIRTY", f"refusing to switch dirty checkout: {name}: {path}")
    for name, path in entries:
        if dry_run:
            print(f"[plan] {name}: switch to {ref}")
        else:
            commit = fetch_branch_checkout(path, ref)
            print(f"[ok] {name}: {ref} {commit[:12]}")
    return 0


def release_ref_kind(top: Path, item: dict[str, Any]) -> str:
    ref = item["ref"]
    if COMMIT_ID_RE.fullmatch(ref) and ref.lower() == item["commit"]:
        return "commit"
    if ref.startswith("refs/tags/"):
        return "tag"
    if ref.startswith("refs/heads/"):
        return "branch"
    branch, tag = f"refs/heads/{ref}", f"refs/tags/{ref}"
    matches = matching_remote_refs(top, item["repository"], branch, tag)
    if len(matches) > 1:
        raise RepoMgrError("E_REF_KIND", f"{item['name']}: ref '{ref}' matches a branch and a tag",
                           ("use refs/heads/ or refs/tags/ in the manifest and run sync again",))
    if branch in matches:
        return "branch"
    if tag in matches:
        return "tag"
    raise RepoMgrError("E_REF_KIND", f"{item['name']}: cannot classify ref '{ref}'; check the manifest and run sync again")


def command_tag(workspace_root_arg: str, tag: str, message: str | None, push: bool,
                dry_run: bool, branch_only: bool = False) -> int:
    top = workspace_directory(Path(workspace_root_arg).resolve())
    state = load_resolved(top)
    commits: dict[Path, str] = {}
    if branch_only:
        if state["workspace"].get("sync_mode") != "tree":
            raise RepoMgrError("E_TAG_SCOPE", "tag --branch-only requires current Tree sync state; run sync first")
        selected = []
        for item in state["repositories"]:
            if item.get("subtree_protected"):
                print(f"[skip] {item['name']}: protected subtree")
                continue
            kind = release_ref_kind(top, item)
            if kind != "branch":
                print(f"[skip] {item['name']}: fixed {kind} {item['ref']}")
                continue
            selected.append(item)
        state = {**state, "repositories": selected}
        commits = {(top / item["checkout"]).resolve(): item["commit"] for item in selected}
        commits[top] = state["workspace"]["top_commit"]
    entries = state_entries(top, state)
    for name, path in entries:
        if not path.is_dir():
            raise RepoMgrError("E_CHECKOUT_MISSING", f"checkout is missing: {name}: {path}")
        if is_top_dirty(path) if path == top else is_dirty(path):
            raise RepoMgrError("E_DIRTY", f"refusing to tag dirty checkout: {name}: {path}")
        if branch_only and repository_commit(path) != commits[path]:
            raise RepoMgrError("E_TAG_HEAD", f"{name}: HEAD differs from synced commit {commits[path]}; run sync first")
        if git_success(["rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"], path):
            raise RepoMgrError("E_TAG_EXISTS", f"tag already exists: {name}: {tag}")
    annotation = message or f"git_repo_mgr workspace tag {tag}"
    for name, path in entries:
        if dry_run:
            target = f" at {commits[path]}" if branch_only else ""
            print(f"[plan] {name}: tag {tag}{target}")
        else:
            target = [commits[path]] if branch_only else []
            git_output(["tag", "-a", "-m", annotation, "--", tag, *target], path)
            print(f"[ok] {name}: tagged {tag}")
    if push and not dry_run:
        for name, path in entries:
            git_output(["push", "origin", f"refs/tags/{tag}"], path)
            print(f"[ok] {name}: pushed {tag}")
    return 0


def command_sync_flat(workspace_root_arg: str, flat_arg: str, shallow: bool) -> int:
    top = workspace_directory(Path(workspace_root_arg).resolve())
    flat_path = Path(flat_arg).resolve()
    state = read_flat_snapshot(flat_path)
    reject_linked_operations(top, state)
    workspace = state["workspace"]
    if state_top_is_git(top, workspace):
        if normalize_repository(repository_origin(top)) != normalize_repository(str(workspace["top_repository"])):
            raise RepoMgrError("E_ORIGIN_CONFLICT", "top repository does not match flat snapshot")
        if is_top_dirty(top):
            raise RepoMgrError("E_DIRTY", f"refusing to update dirty top checkout: {top}")
        checkout_commit(top, str(workspace["top_commit"]))
    for item in state["repositories"]:
        target = item.get("commit", item["ref"])
        item["commit"] = materialize_repository(top / item["checkout"], item["repository"], target, shallow, flat=True)
    state_dir(top).mkdir(parents=True, exist_ok=True)
    (state_dir(top) / RESOLVED_NAME).write_text(state_to_toml(state), encoding="utf-8")
    print(f"synced flat manifest: {flat_path}")
    return 0


def admin_targets(top: Path, state: dict[str, Any]) -> list[RepositoryTarget]:
    reject_linked_operations(top, state)
    result: list[RepositoryTarget] = []
    for record in state_records(top, state):
        path = record["path"]
        if not isinstance(path, Path):
            raise RepoMgrError("E_RESOLVED", "invalid checkout path in resolved state")
        result.append(
            RepositoryTarget(
                name=str(record["name"]),
                repository=str(record["repository"]),
                checkout=str(record["checkout"]),
                commit=repository_commit(path),
                ref=str(record["ref"]),
            )
        )
    return result


def admin_context(workspace_root_arg: str, config_arg: str | None) -> tuple[Path, AdminConfig, list[RepositoryTarget]]:
    top = ensure_git_repository(Path(workspace_root_arg).resolve())
    state = load_resolved(top)
    config = load_admin_config(top, config_arg, tomllib.loads)
    return top, config, admin_targets(top, state)


def admin_statuses(
    config: AdminConfig,
    targets: list[RepositoryTarget],
    branch: str | None = None,
) -> list[PolicyStatus]:
    selected_branch = branch or config.branch
    clients: dict[str, Any] = {}
    statuses: list[PolicyStatus] = []
    for target in targets:
        provider, _ = provider_for_repository(config, target.repository)
        client = clients.get(provider.name)
        if client is None:
            client = provider_client(provider)
            clients[provider.name] = client
        statuses.append(client.status(target, selected_branch))
    return statuses


def admin_client_map(config: AdminConfig) -> dict[str, Any]:
    clients: dict[str, Any] = {}
    for provider in config.providers:
        clients[provider.name] = provider_client(provider)
    return clients


def command_admin_policy_status(workspace_root_arg: str, config_arg: str | None) -> int:
    top, config, targets = admin_context(workspace_root_arg, config_arg)
    clients = admin_client_map(config)
    for provider in config.providers:
        print(f"[provider] {provider.name}: {provider.kind} as {clients[provider.name].identity()}")
    failures = 0
    for status in admin_statuses(config, targets):
        marker = "ok" if status.protected else "missing"
        print(f"[{marker}] {status.target.name}: {status.provider.name} {config.branch} {status.mode}")
        if not status.protected:
            failures += 1
    return 1 if failures else 0


def command_admin_policy_diff(workspace_root_arg: str, config_arg: str | None) -> int:
    _, config, targets = admin_context(workspace_root_arg, config_arg)
    failures = 0
    for status in admin_statuses(config, targets):
        matches = status.protected and status.mode == config.baseline_mode
        marker = "ok" if matches else "drift"
        print(
            f"[{marker}] {status.target.name}: expected {config.baseline_mode}, "
            f"actual {status.mode}"
        )
        if not matches:
            failures += 1
    return 1 if failures else 0


def lock_state_path(top: Path, lock_id: str) -> Path:
    return admin_state_dir(top) / "locks" / f"{lock_id}.json"


def validate_protection_branch(top: Path, targets: list[RepositoryTarget], branch: str) -> None:
    if run_git(["check-ref-format", "--branch", branch], top).returncode != 0:
        raise RepoMgrError("E_BRANCH", f"invalid branch name: {branch}")

    missing: list[str] = []
    remote_ref = f"refs/heads/{branch}"
    for target in targets:
        path = top / target.checkout
        if run_git(["ls-remote", "--exit-code", "--heads", "origin", remote_ref], path).returncode != 0:
            missing.append(f"{target.name}: origin/{branch} not found")
    if missing:
        raise RepoMgrError(
            "E_BRANCH_MISSING",
            f"branch '{branch}' does not exist in every checkout",
            tuple(missing),
        )


def apply_policy_mode(
    top: Path,
    config: AdminConfig,
    targets: list[RepositoryTarget],
    mode: str,
    operation: str,
    state_path: Path | None,
    dry_run: bool,
    branch: str | None = None,
) -> int:
    if mode not in {"read-only", "integration-only"}:
        raise RepoMgrError("E_POLICY", f"unsupported policy mode: {mode}")
    selected_branch = branch or config.branch
    statuses = admin_statuses(config, targets, selected_branch)
    clients = admin_client_map(config)
    state: dict[str, Any] = {
        "operation": operation,
        "timestamp": now_text(),
        "branch": selected_branch,
        "mode": mode,
        "status": "planned" if dry_run else "in_progress",
        "repositories": [
            {
                "name": status.target.name,
                "repository": status.target.repository,
                "checkout": status.target.checkout,
                "provider": status.provider.name,
                "project": status.project,
                "raw_policy": status.raw,
                "applied": False,
            }
            for status in statuses
        ],
    }
    if state_path is not None and not dry_run:
        write_json(state_path, state)
    for item in state["repositories"]:
        name = str(item["name"])
        if dry_run:
            print(f"[plan] {name}: {selected_branch} -> {mode}")
            continue
        client = clients[str(item["provider"])]
        client.apply_mode(str(item["project"]), selected_branch, mode, item["raw_policy"])
        item["applied"] = True
        if state_path is not None:
            write_json(state_path, state)
        print(f"[ok] {name}: {selected_branch} -> {mode}")
    state["status"] = "complete"
    if state_path is not None and not dry_run:
        write_json(state_path, state)
    if not dry_run:
        append_audit(
            top,
            {
                "operation": operation,
                "branch": selected_branch,
                "mode": mode,
                "state": str(state_path) if state_path else None,
                "dry_run": dry_run,
            },
        )
    return 0


def command_admin_lock_main(
    workspace_root_arg: str,
    config_arg: str | None,
    mode: str,
    lock_id: str | None,
    dry_run: bool,
) -> int:
    top, config, targets = admin_context(workspace_root_arg, config_arg)
    generated_id = f"main-{datetime_stamp()}"
    selected_id = lock_id or generated_id
    path = lock_state_path(top, selected_id)
    if path.exists():
        raise RepoMgrError("E_LOCK", f"lock state already exists: {path}")
    result = apply_policy_mode(top, config, targets, mode, "lock-main", path, dry_run)
    if not dry_run:
        print(f"lock_id: {selected_id}")
    return result


def datetime_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def command_admin_unlock_main(workspace_root_arg: str, config_arg: str | None, lock_id: str, dry_run: bool) -> int:
    top, config, _ = admin_context(workspace_root_arg, config_arg)
    path = lock_state_path(top, lock_id)
    state = read_json(path)
    if state.get("operation") != "lock-main":
        raise RepoMgrError("E_LOCK", f"not a lock state: {path}")
    clients = admin_client_map(config)
    repositories = state.get("repositories")
    if not isinstance(repositories, list):
        raise RepoMgrError("E_LOCK", f"invalid lock state: {path}")
    for item in repositories:
        if not isinstance(item, dict):
            raise RepoMgrError("E_LOCK", f"invalid lock state: {path}")
        name = str(item.get("name", "unknown"))
        provider_name = item.get("provider")
        project = item.get("project")
        raw = item.get("raw_policy")
        if not isinstance(provider_name, str) or not isinstance(project, str):
            raise RepoMgrError("E_LOCK", f"invalid lock entry: {name}")
        if dry_run:
            print(f"[plan] {name}: restore {config.branch} policy")
            continue
        clients[provider_name].restore(project, config.branch, raw if isinstance(raw, dict) else None)
        print(f"[ok] {name}: restored {config.branch} policy")
    if not dry_run:
        state["status"] = "unlocked"
        state["unlocked_at"] = now_text()
        write_json(path, state)
    if not dry_run:
        append_audit(
            top,
            {"operation": "unlock-main", "branch": config.branch, "lock_id": lock_id, "dry_run": dry_run},
        )
    return 0


def command_admin_policy_apply(workspace_root_arg: str, config_arg: str | None, dry_run: bool) -> int:
    top, config, targets = admin_context(workspace_root_arg, config_arg)
    return apply_policy_mode(
        top,
        config,
        targets,
        config.baseline_mode,
        "policy-apply",
        None,
        dry_run,
    )


def command_admin_protect(
    workspace_root_arg: str,
    config_arg: str | None,
    branch: str,
    mode: str,
    dry_run: bool,
) -> int:
    top, config, targets = admin_context(workspace_root_arg, config_arg)
    validate_protection_branch(top, targets, branch)
    return apply_policy_mode(top, config, targets, mode, "protect", None, dry_run, branch)


def command_admin_unprotect(
    workspace_root_arg: str,
    config_arg: str | None,
    branch: str,
    dry_run: bool,
) -> int:
    top, config, targets = admin_context(workspace_root_arg, config_arg)
    validate_protection_branch(top, targets, branch)
    statuses = admin_statuses(config, targets, branch)
    clients = admin_client_map(config)
    for status in statuses:
        if dry_run:
            print(f"[plan] {status.target.name}: remove {branch} protection")
            continue
        clients[status.provider.name].restore(status.project, branch, None)
        print(f"[ok] {status.target.name}: removed {branch} protection")
    if not dry_run:
        append_audit(top, {"operation": "unprotect", "branch": branch, "dry_run": dry_run})
    return 0


def release_state_path(top: Path, name: str) -> Path:
    return admin_state_dir(top) / "releases" / f"{name}.json"


def release_precheck(top: Path, config: AdminConfig, targets: list[RepositoryTarget], tag: str) -> None:
    failures: list[str] = []
    status_by_name = {status.target.name: status for status in admin_statuses(config, targets)}
    for target in targets:
        path = top / target.checkout
        dirty = is_top_dirty(path) if target.checkout == "." else is_dirty(path)
        if dirty:
            failures.append(f"{target.name}: dirty checkout")
            continue
        main_commit = resolve_ref(path, config.branch)
        head_commit = repository_commit(path)
        if head_commit != main_commit:
            failures.append(f"{target.name}: HEAD is not origin/{config.branch}")
        status = status_by_name[target.name]
        if not status.protected:
            failures.append(f"{target.name}: {config.branch} is not protected")
        if git_success(["rev-parse", "--verify", "--quiet", f"refs/tags/{tag}"], path):
            failures.append(f"{target.name}: tag already exists: {tag}")
    if failures:
        raise RepoMgrError("E_RELEASE_PRECHECK", "release precheck failed", tuple(failures))


def command_admin_release(
    workspace_root_arg: str,
    config_arg: str | None,
    name: str,
    push: bool,
    dry_run: bool,
) -> int:
    top, config, targets = admin_context(workspace_root_arg, config_arg)
    path = release_state_path(top, name)
    if path.exists():
        raise RepoMgrError("E_RELEASE", f"release state already exists: {path}")
    release_precheck(top, config, targets, name)
    state = {
        "operation": "release",
        "name": name,
        "timestamp": now_text(),
        "branch": config.branch,
        "push": push,
        "status": "planned" if dry_run else "in_progress",
        "repositories": [
            {
                "name": target.name,
                "checkout": target.checkout,
                "commit": repository_commit(top / target.checkout),
                "tag_created": False,
                "tag_pushed": False,
            }
            for target in targets
        ],
    }
    if not dry_run:
        write_json(path, state)
        snapshot = path.with_suffix(".toml")
        snapshot.write_text(state_to_toml(load_resolved(top)), encoding="utf-8")
    return continue_release(top, state, path, dry_run)


def continue_release(top: Path, state: dict[str, Any], path: Path, dry_run: bool) -> int:
    name = state.get("name")
    push = bool(state.get("push", False))
    repositories = state.get("repositories")
    if not isinstance(name, str) or not isinstance(repositories, list):
        raise RepoMgrError("E_RELEASE", f"invalid release state: {path}")
    for item in repositories:
        if not isinstance(item, dict):
            raise RepoMgrError("E_RELEASE", f"invalid release state: {path}")
        checkout = item.get("checkout")
        commit = item.get("commit")
        name_item = item.get("name")
        if not all(isinstance(value, str) for value in (checkout, commit, name_item)):
            raise RepoMgrError("E_RELEASE", f"invalid release entry: {path}")
        repo_path = top / checkout
        if repository_commit(repo_path) != commit:
            raise RepoMgrError("E_RELEASE", f"release commit changed: {name_item}")
        tag_commit = run_git(["rev-parse", "--verify", f"refs/tags/{name}^{{commit}}"], repo_path)
        if item.get("tag_created"):
            if tag_commit.returncode != 0 or tag_commit.stdout.strip() != commit:
                raise RepoMgrError("E_RELEASE", f"release tag mismatch: {name_item}: {name}")
        elif dry_run:
            print(f"[plan] {name_item}: create tag {name}")
        else:
            if tag_commit.returncode == 0:
                raise RepoMgrError("E_RELEASE", f"release tag already exists: {name_item}: {name}")
            git_output(["tag", "-a", name, "-m", f"git_repo_mgr release {name}"], repo_path)
            item["tag_created"] = True
            write_json(path, state)
            print(f"[ok] {name_item}: tagged {name}")
        if push and not item.get("tag_pushed"):
            if dry_run:
                print(f"[plan] {name_item}: push tag {name}")
            else:
                git_output(["push", "origin", f"refs/tags/{name}"], repo_path)
                item["tag_pushed"] = True
                write_json(path, state)
                print(f"[ok] {name_item}: pushed {name}")
    if not dry_run:
        state["status"] = "complete"
        state["completed_at"] = now_text()
        write_json(path, state)
        append_audit(top, {"operation": "release", "name": name, "state": str(path)})
    return 0


def command_admin_release_resume(workspace_root_arg: str, config_arg: str | None, name: str, dry_run: bool) -> int:
    top, config, targets = admin_context(workspace_root_arg, config_arg)
    path = release_state_path(top, name)
    state = read_json(path)
    if state.get("operation") != "release":
        raise RepoMgrError("E_RELEASE", f"not a release state: {path}")
    if state.get("branch") != config.branch:
        raise RepoMgrError("E_RELEASE", f"release branch differs from admin config: {path}")
    release_precheck_resume(top, config, targets, state)
    return continue_release(top, state, path, dry_run)


def release_precheck_resume(
    top: Path,
    config: AdminConfig,
    targets: list[RepositoryTarget],
    state: dict[str, Any],
) -> None:
    target_names = {target.name for target in targets}
    repositories = state.get("repositories")
    if not isinstance(repositories, list):
        raise RepoMgrError("E_RELEASE", "invalid release repository list")
    for item in repositories:
        if not isinstance(item, dict) or item.get("name") not in target_names:
            raise RepoMgrError("E_RELEASE", "workspace does not match release state")
        checkout = item.get("checkout")
        commit = item.get("commit")
        if not isinstance(checkout, str) or not isinstance(commit, str):
            raise RepoMgrError("E_RELEASE", "invalid release repository entry")
        repo_path = top / checkout
        if repository_commit(repo_path) != commit or resolve_ref(repo_path, config.branch) != commit:
            raise RepoMgrError(
                "E_RELEASE_PRECHECK",
                f"release commit is no longer origin/{config.branch}: {item.get('name')}",
            )
    for status in admin_statuses(config, targets):
        if not status.protected:
            raise RepoMgrError("E_RELEASE_PRECHECK", f"{status.target.name}: {config.branch} is not protected")


def command_admin_audit(workspace_root_arg: str) -> int:
    top = ensure_git_repository(Path(workspace_root_arg).resolve())
    path = admin_state_dir(top) / "audit.jsonl"
    try:
        print(path.read_text(encoding="utf-8"), end="")
    except FileNotFoundError:
        print("no admin audit records")
    return 0


def read_flat_snapshot(path: Path) -> dict[str, Any]:
    data = read_toml(path, "git_deps_flat.toml")
    workspace = data.get("workspace")
    repositories = data.get("repository", [])
    if not isinstance(workspace, dict) or not isinstance(repositories, list):
        raise RepoMgrError("E_FLAT", f"invalid flat snapshot: {path}")
    required_workspace = ("top_name", "top_repository", "top_commit")
    if any(not isinstance(workspace.get(key), str) for key in required_workspace):
        raise RepoMgrError("E_FLAT", f"invalid workspace section: {path}")
    remotes = remote_urls(data, path)
    entries = []
    seen_repositories: set[str] = set()
    seen_names: set[str] = set()
    for item in repositories:
        if not isinstance(item, dict):
            raise RepoMgrError("E_FLAT", f"invalid repository entry: {path}")
        repository = resolve_repository(item, remotes, path)
        name = validate_checkout_name(item["name"]) if "name" in item else repository_basename(repository)
        checkout = f"import/{name}"
        if "checkout" in item and (
            not isinstance(item["checkout"], str) or Path(item["checkout"]) != Path(checkout)
        ):
            raise RepoMgrError("E_FLAT", f"flat snapshot checkout must be {checkout}: {item['checkout']}")
        ref = item.get("ref")
        if not isinstance(ref, str) or not ref.strip() or ref.strip().startswith("-"):
            raise RepoMgrError("E_FLAT", f"{name}: ref must be a non-empty string not starting with '-': {path}")
        entry = {"name": name, "repository": repository, "ref": ref.strip(), "checkout": checkout}
        if "commit" in item:
            commit = item["commit"]
            if not isinstance(commit, str) or not COMMIT_ID_RE.fullmatch(commit):
                raise RepoMgrError("E_FLAT", f"{name}: legacy commit must be a full commit ID: {path}")
            entry["commit"] = commit
        for field in ("local_path", "force_ref", "requested_refs"):
            if field in item:
                entry[field] = item[field]
        repository_key = normalize_repository(repository)
        name_key = os.path.normcase(name)
        if repository_key in seen_repositories or name_key in seen_names:
            raise RepoMgrError("E_FLAT", f"duplicate repository or checkout name: {name}: {path}")
        seen_repositories.add(repository_key)
        seen_names.add(name_key)
        entries.append(entry)
    return {"workspace": {"schema_version": SCHEMA_VERSION, **workspace}, "repositories": entries}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Manage a recursively declared multi-Git workspace.",
    )
    parser.add_argument("--version", action="version", version="git_repo_mgr 0.1.0")
    subparsers = parser.add_subparsers(dest="command", required=True)

    template_parser = subparsers.add_parser("template", help="create a git_deps.toml template without Git or network access")
    template_parser.add_argument("-o", "--output", default=MANIFEST_NAME, help="output file, default: git_deps.toml")

    root_parser = subparsers.add_parser("show-root", help="show inferred workspace without syncing or writing files")
    root_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace directory")

    sync_parser = subparsers.add_parser("sync", help="recursively sync git_deps.toml")
    sync_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    sync_mode = sync_parser.add_mutually_exclusive_group()
    sync_mode.add_argument("--flat", help="sync a git_deps_flat.toml manifest without traversing dependencies")
    sync_mode.add_argument("--ref", help="sync dependencies at a common branch or tag; overrides only the root workspace.sync_ref")
    sync_parser.add_argument("--shallow", action="store_true", help="use depth-1 clone for new checkouts")

    status_parser = subparsers.add_parser("status", help="show resolved checkout status")
    status_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")

    forall_parser = subparsers.add_parser("forall", help="run one shell command in every checkout")
    forall_parser.add_argument(
        "-c",
        "--command",
        dest="shell_command",
        required=True,
        help="shell command to execute",
    )
    forall_parser.add_argument("projects", nargs="*", help="optional top/import project names")
    forall_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    forall_parser.add_argument("--fail-fast", action="store_true", help="stop after the first failed command")
    forall_parser.add_argument("--dry-run", action="store_true", help="show planned commands only")

    graph_parser = subparsers.add_parser("graph", help="show saved dependency graph")
    graph_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    graph_parser.add_argument("--format", choices=("tree", "json"), default="tree")

    flat_parser = subparsers.add_parser("export-flat", help="export the resolved commit snapshot")
    flat_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    flat_parser.add_argument("-o", "--output", default="git_deps_flat.toml", help="snapshot output path")
    flat_parser.add_argument("--verbose", action="store_true", help="include ref and commit metadata in the snapshot")

    switch_parser = subparsers.add_parser("switch", help="switch every checkout to one branch, tag, or commit")
    switch_parser.add_argument("ref", help="branch, tag, or commit")
    switch_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    switch_parser.add_argument("--dry-run", action="store_true", help="show planned changes only")

    tag_parser = subparsers.add_parser("tag", help="create one annotated tag in every checkout")
    tag_parser.add_argument("name", help="tag name")
    tag_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    tag_parser.add_argument("-m", "--message", help="annotated tag message")
    tag_parser.add_argument("--push", action="store_true", help="push tags after local creation")
    tag_parser.add_argument("--dry-run", action="store_true", help="show planned changes only")
    tag_parser.add_argument("--branch-only", action="store_true", help="tag the workspace root and branch dependencies from Tree sync")

    admin_parser = subparsers.add_parser("admin", help="run provider-backed integration authority commands")
    admin_subparsers = admin_parser.add_subparsers(dest="admin_command", required=True)

    policy_status_parser = admin_subparsers.add_parser("policy-status", help="show default branch protection")
    policy_status_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    policy_status_parser.add_argument("--config", help="admin TOML configuration path")

    policy_diff_parser = admin_subparsers.add_parser("policy-diff", help="compare default branch policy with baseline")
    policy_diff_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    policy_diff_parser.add_argument("--config", help="admin TOML configuration path")

    policy_apply_parser = admin_subparsers.add_parser("policy-apply", help="apply baseline default branch policy")
    policy_apply_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    policy_apply_parser.add_argument("--config", help="admin TOML configuration path")
    policy_apply_parser.add_argument("--dry-run", action="store_true", help="show planned changes only")

    protect_parser = admin_subparsers.add_parser("protect", help="protect one branch across all repositories")
    protect_parser.add_argument("branch", help="existing remote branch to protect")
    protect_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    protect_parser.add_argument("--config", help="admin TOML configuration path")
    protect_parser.add_argument("--mode", choices=("read-only", "integration-only"), default="integration-only")
    protect_parser.add_argument("--dry-run", action="store_true", help="show planned changes only")

    unprotect_parser = admin_subparsers.add_parser("unprotect", help="remove one branch protection across all repositories")
    unprotect_parser.add_argument("branch", help="existing remote branch to unprotect")
    unprotect_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    unprotect_parser.add_argument("--config", help="admin TOML configuration path")
    unprotect_parser.add_argument("--dry-run", action="store_true", help="show planned changes only")

    lock_parser = admin_subparsers.add_parser("lock-main", help="temporarily lock the default branch across all repositories")
    lock_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    lock_parser.add_argument("--config", help="admin TOML configuration path")
    lock_parser.add_argument("--mode", choices=("read-only", "integration-only"), default="read-only")
    lock_parser.add_argument("--lock-id", help="stable lock state identifier")
    lock_parser.add_argument("--dry-run", action="store_true", help="show planned changes only")

    unlock_parser = admin_subparsers.add_parser("unlock-main", help="restore a saved main branch policy")
    unlock_parser.add_argument("lock_id", help="lock identifier returned by lock-main")
    unlock_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    unlock_parser.add_argument("--config", help="admin TOML configuration path")
    unlock_parser.add_argument("--dry-run", action="store_true", help="show planned changes only")

    release_parser = admin_subparsers.add_parser("release", help="snapshot and tag the protected default branch integration")
    release_parser.add_argument("name", help="release tag name")
    release_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    release_parser.add_argument("--config", help="admin TOML configuration path")
    release_parser.add_argument("--push", action="store_true", help="push release tags after local creation")
    release_parser.add_argument("--dry-run", action="store_true", help="show planned actions only")

    resume_parser = admin_subparsers.add_parser("release-resume", help="continue an interrupted release")
    resume_parser.add_argument("name", help="release tag name")
    resume_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    resume_parser.add_argument("--config", help="admin TOML configuration path")
    resume_parser.add_argument("--dry-run", action="store_true", help="show planned actions only")

    audit_parser = admin_subparsers.add_parser("audit", help="print local admin audit records")
    audit_parser.add_argument("--workspace", "-w", dest="workspace_root", help="explicit workspace; otherwise find unique ancestor state or manifest")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == "template":
            return command_template(args.output)
        top, source = locate_workspace(args.workspace_root)
        args.workspace_root = str(top)
        if args.command in {"sync", "show-root"}:
            print(f"root_dir: {top} ({source})")
        if args.command == "show-root":
            return 0
        if args.command == "sync":
            if args.flat:
                return command_sync_flat(args.workspace_root, args.flat, args.shallow)
            return command_sync(args.workspace_root, args.shallow, args.ref)
        if args.command == "status":
            return command_status(args.workspace_root)
        if args.command == "forall":
            return command_forall(
                args.workspace_root,
                args.shell_command,
                args.projects,
                args.fail_fast,
                args.dry_run,
            )
        if args.command == "graph":
            return command_graph(args.workspace_root, args.format)
        if args.command == "export-flat":
            return command_export_flat(args.workspace_root, args.output, args.verbose)
        if args.command == "switch":
            return command_switch(args.workspace_root, args.ref, args.dry_run)
        if args.command == "tag":
            return command_tag(args.workspace_root, args.name, args.message, args.push, args.dry_run, args.branch_only)
        if args.command == "admin":
            if args.admin_command == "policy-status":
                return command_admin_policy_status(args.workspace_root, args.config)
            if args.admin_command == "policy-diff":
                return command_admin_policy_diff(args.workspace_root, args.config)
            if args.admin_command == "policy-apply":
                return command_admin_policy_apply(args.workspace_root, args.config, args.dry_run)
            if args.admin_command == "protect":
                return command_admin_protect(
                    args.workspace_root,
                    args.config,
                    args.branch,
                    args.mode,
                    args.dry_run,
                )
            if args.admin_command == "unprotect":
                return command_admin_unprotect(args.workspace_root, args.config, args.branch, args.dry_run)
            if args.admin_command == "lock-main":
                return command_admin_lock_main(args.workspace_root, args.config, args.mode, args.lock_id, args.dry_run)
            if args.admin_command == "unlock-main":
                return command_admin_unlock_main(args.workspace_root, args.config, args.lock_id, args.dry_run)
            if args.admin_command == "release":
                return command_admin_release(args.workspace_root, args.config, args.name, args.push, args.dry_run)
            if args.admin_command == "release-resume":
                return command_admin_release_resume(args.workspace_root, args.config, args.name, args.dry_run)
            if args.admin_command == "audit":
                return command_admin_audit(args.workspace_root)
    except (RepoMgrError, AdminError) as exc:
        print(f"ERROR [{exc.code}]: {exc.message}", file=sys.stderr)
        for detail in exc.details:
            print(detail, file=sys.stderr)
        return 1
    raise AssertionError(f"unhandled command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
