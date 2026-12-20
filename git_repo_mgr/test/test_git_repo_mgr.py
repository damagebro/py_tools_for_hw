from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tomllib
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SCRIPT_DIR))

import git_repo_mgr as mgr
from admin_policy import PolicyStatus


main = mgr.main


class FakeProviderClient:
    applied: list[tuple[str, str, str]] = []
    restored: list[tuple[str, str]] = []

    def __init__(self, config: object) -> None:
        self.config = config

    def identity(self) -> str:
        return "release-bot"

    def status(self, target: object, branch: str) -> PolicyStatus:
        return PolicyStatus(
            target=target,
            provider=self.config,
            project=f"company/{target.name}",
            protected=True,
            mode="integration-only",
            raw={"mode": "integration-only"},
        )

    def apply_mode(self, project: str, branch: str, mode: str, current: object) -> None:
        self.applied.append((project, branch, mode))

    def restore(self, project: str, branch: str, raw: object) -> None:
        self.restored.append((project, branch))


class GitRepoMgrTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(__file__).resolve().parent / "_work" / uuid.uuid4().hex
        self.work.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)

    def git(self, args: list[str], cwd: Path) -> str:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if result.returncode != 0:
            self.fail(f"git {' '.join(args)} failed: {result.stderr or result.stdout}")
        return result.stdout.strip()

    def create_repo(self, name: str, manifest: str = "") -> Path:
        path = self.work / "source" / name
        path.mkdir(parents=True)
        self.git(["init", "-q", "-b", "main"], path)
        self.git(["config", "user.email", "test@example.com"], path)
        self.git(["config", "user.name", "Git Repo Mgr Test"], path)
        (path / "git_deps.toml").write_text(manifest, encoding="utf-8")
        (path / "README.txt").write_text(f"{name}\n", encoding="utf-8")
        self.git(["add", "."], path)
        self.git(["commit", "-q", "-m", "initial"], path)
        return path

    def prepare_top(self, manifest: str) -> Path:
        top = self.create_repo("top", manifest)
        self.git(["remote", "add", "origin", str(top)], top)
        return top

    def invoke(self, args: list[str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    @staticmethod
    def dependency(repository: Path, ref: str = "main") -> str:
        return (
            "[[dependency]]\n"
            f"repository = {json.dumps(str(repository))}\n"
            f"ref = {json.dumps(ref)}\n"
        )

    def test_workspace_sync_ref_validation(self) -> None:
        path = Path("git_deps.toml")
        self.assertIsNone(mgr.parse_workspace_sync_ref({}, path))
        self.assertIsNone(mgr.parse_workspace_sync_ref({"workspace": {}}, path))
        self.assertEqual(mgr.parse_workspace_sync_ref({"workspace": {"sync_ref": " soc_dev "}}, path), "soc_dev")
        for workspace in ([], "main", {"sync_ref": True}, {"sync_ref": 1}, {"sync_ref": []},
                          {"sync_ref": ""}, {"sync_ref": "  "}, {"sync_ref": " -main"}):
            with self.subTest(workspace=workspace):
                with self.assertRaises(mgr.RepoMgrError) as error:
                    mgr.parse_workspace_sync_ref({"workspace": workspace}, path)
                self.assertEqual(error.exception.code, "E_MANIFEST")

    def test_workspace_sync_ref_selects_tree_and_cli_overrides(self) -> None:
        old = self.create_repo("old")
        leaf = self.create_repo("leaf")
        self.git(["branch", "soc_dev"], leaf)
        mid = self.create_repo("mid", self.dependency(old))
        self.git(["switch", "-c", "soc_dev"], mid)
        (mid / mgr.MANIFEST_NAME).write_text(self.dependency(leaf), encoding="utf-8")
        self.git(["commit", "-am", "integration dependency"], mid)
        dev_commit = self.git(["rev-parse", "HEAD"], mid)
        self.git(["switch", "main"], mid)
        top = self.prepare_top(
            '[workspace]\nsync_ref = " soc_dev "\n' + self.dependency(mid) + "force_ref = true\n",
        )
        root_commit = self.git(["rev-parse", "HEAD"], top)
        workspace = ["-w", str(top)]
        code, _, err = self.invoke(["sync", *workspace])
        self.assertEqual(code, 0, err)
        state = mgr.load_resolved(top)
        self.assertEqual({item["name"]: item["ref"] for item in state["repositories"]},
                         {"mid": "soc_dev", "leaf": "soc_dev"})
        self.assertEqual(self.git(["rev-parse", "HEAD"], top / "import/mid"), dev_commit)
        self.assertFalse((top / "import/old").exists())
        code, _, err = self.invoke(["sync", "--ref", "main", *workspace])
        self.assertEqual(code, 0, err)
        self.assertEqual({item["name"]: item["ref"] for item in mgr.load_resolved(top)["repositories"]},
                         {"mid": "main", "old": "main"})
        self.assertEqual(self.git(["rev-parse", "HEAD"], top), root_commit)
        flat = top / ".git_repo" / "snapshot.toml"
        code, _, err = self.invoke(["export-flat", "-o", str(flat), *workspace])
        self.assertEqual(code, 0, err)
        locked_commits = {item["commit"] for item in mgr.load_resolved(top)["repositories"]}
        with patch.object(mgr.WorkspaceResolver, "resolve", side_effect=AssertionError("flat must not resolve Tree")):
            code, _, err = self.invoke(["sync", "--flat", str(flat), *workspace])
        self.assertEqual(code, 0, err)
        self.assertEqual({item["ref"] for item in mgr.load_resolved(top)["repositories"]}, locked_commits)

    def test_sync_ref_rejects_ordinary_dependency_even_if_ref_matches(self) -> None:
        leaf = self.create_repo("leaf", '[workspace]\nsync_ref = "main"\n')
        mid = self.create_repo("mid", self.dependency(leaf))
        top = self.prepare_top("")
        for boundary in (False, True):
            with self.subTest(subtree=boundary):
                (top / mgr.MANIFEST_NAME).write_text(
                    '[workspace]\nsync_ref = "main"\n' + self.dependency(mid)
                    + ("subtree_ref = true\n" if boundary else ""), encoding="utf-8",
                )
                code, _, err = self.invoke(["sync", "-w", str(top)])
                self.assertEqual(code, 1)
                self.assertIn("E_MANIFEST", err)
                self.assertIn("workspace.sync_ref is only allowed", err)
                self.assertIn("top -> mid -> leaf", err)
                self.assertIn("git_deps.toml @ main", err)
                self.assertFalse((top / ".git_repo/resolved.toml").exists())

    def test_tag_branch_only_targets_synced_branch_checkouts(self) -> None:
        common = self.create_repo("common_ip")
        self.git(["tag", "-a", "stable", "-m", "stable"], common)
        dma = self.create_repo("dma")
        dma_commit = self.git(["rev-parse", "HEAD"], dma)
        cpu = self.create_repo("cpu", self.dependency(common, "stable"))
        top = self.prepare_top(self.dependency(common, "stable")
                               + self.dependency(cpu) + self.dependency(dma, dma_commit))
        workspace = ["-w", str(top)]
        code, _, err = self.invoke(["sync", *workspace])
        self.assertEqual(code, 0, err)
        (top / "import" / "dma" / "untracked.txt").touch()
        args = ["tag", "release-v1", "--branch-only", "--push", *workspace]
        code, output, err = self.invoke([*args, "--dry-run"])
        self.assertEqual(code, 0, err)
        self.assertIn("[plan] top:", output)
        self.assertIn("[plan] cpu:", output)
        self.assertIn("[skip] common_ip: fixed tag", output)
        self.assertIn("[skip] dma: fixed commit", output)
        self.assertNotIn("release-v1", self.git(["tag", "--list"], cpu))
        code, _, err = self.invoke(args)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.git(["rev-parse", "release-v1^{commit}"], cpu),
                         self.git(["rev-parse", "HEAD"], top / "import" / "cpu"))
        self.assertIn("release-v1", self.git(["tag", "--list"], top))
        for remote in (common, dma):
            self.assertNotIn("release-v1", self.git(["tag", "--list"], remote))
            self.assertNotIn("release-v1", self.git(["tag", "--list"], top / "import" / remote.name))

    def test_uniform_sync_and_nested_subtree_protection(self) -> None:
        old = self.create_repo("old")
        shared = self.create_repo("shared")
        self.git(["branch", "vendor-dev"], shared)
        vendor = self.create_repo("vendor", '[workspace]\nsync_ref = "vendor-dev"\n' + self.dependency(shared))
        dut_ip = self.create_repo("dut_ip")
        self.git(["branch", "dut-dev"], dut_ip)
        dut = self.create_repo("dut", self.dependency(old))
        tb = self.create_repo("tb", self.dependency(old))
        self.git(["tag", "vendor-v2"], vendor)
        (dut / mgr.MANIFEST_NAME).write_text(
            '[workspace]\nsync_ref = "dut-dev"\n' + self.dependency(dut_ip)
            + self.dependency(vendor, "vendor-v2") + "subtree_ref = true\n", encoding="utf-8",
        )
        self.git(["commit", "-am", "DUT release manifest"], dut)
        self.git(["tag", "dut-v1"], dut)
        self.git(["switch", "-c", "tb-dev"], tb)
        (tb / mgr.MANIFEST_NAME).write_text(
            self.dependency(vendor, "vendor-v2") + "subtree_ref = true\n", encoding="utf-8",
        )
        self.git(["commit", "-am", "TB development manifest"], tb)
        self.git(["switch", "main"], tb)
        top = self.prepare_top(
            '[workspace]\nsync_ref = "tb-dev"\n' + self.dependency(tb) + "force_ref = true\n"
            + self.dependency(dut, "dut-v1") + "subtree_ref = true\n",
        )
        root_commit = self.git(["rev-parse", "HEAD"], top)
        workspace = ["--workspace", str(top)]
        code, _, err = self.invoke(["sync", "--ref", "missing-ref", *workspace])
        self.assertNotEqual(code, 0)
        self.assertIn("E_REF_NOT_FOUND", err)
        self.assertFalse((top / "import" / "tb").exists())
        code, _, err = self.invoke(["sync", "--ref", "tb-dev", *workspace])
        self.assertEqual(code, 0, err)
        code, _, err = self.invoke(["sync", *workspace])
        self.assertEqual(code, 0, err)
        state = mgr.load_resolved(top)
        self.assertEqual(self.git(["rev-parse", "HEAD"], top), root_commit)
        self.assertEqual(
            {item["name"]: item["ref"] for item in state["repositories"]},
            {"tb": "tb-dev", "dut": "dut-v1", "dut_ip": "dut-dev",
             "vendor": "vendor-v2", "shared": "vendor-dev"},
        )
        self.assertEqual(
            {item["name"] for item in state["repositories"] if item.get("subtree_protected")},
            {"dut", "dut_ip", "vendor", "shared"},
        )
        for command in (["switch", "main"], ["tag", "test"], ["forall", "-c", "git status"]):
            code, out, err = self.invoke([*command, *workspace, "--dry-run"])
            self.assertEqual(code, 0, err)
            self.assertIn("[plan] tb", out)
            for protected in ("dut", "dut_ip", "vendor", "shared"):
                self.assertNotIn(f"[plan] {protected}", out)
        code, _, err = self.invoke(["forall", "-c", "git status", "shared", *workspace])
        self.assertNotEqual(code, 0)
        self.assertIn("E_SUBTREE_PROTECTED", err)
        flat = top / ".git_repo" / "snapshot.toml"
        code, _, err = self.invoke(["export-flat", "-o", str(flat), *workspace])
        self.assertEqual(code, 0, err)
        self.assertNotIn("subtree_protected", flat.read_text(encoding="utf-8"))
        code, _, err = self.invoke(["sync", "--flat", str(flat), *workspace])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(mgr.state_entries(top, mgr.load_resolved(top))), 6)

    def test_shared_checkout_revisits_descendants_under_subtree_policy(self) -> None:
        leaf = self.create_repo("leaf")
        shared = self.create_repo("shared", self.dependency(leaf))
        self.git(["tag", "v1"], shared)
        self.git(["tag", "v1"], leaf)
        top = self.prepare_top(
            self.dependency(shared, "v1") + self.dependency(shared, "v1") + "subtree_ref = true\n"
            + self.dependency(leaf, "v1") + "force_ref = true\n",
        )
        code, _, err = self.invoke(["sync", "-w", str(top)])
        self.assertNotEqual(code, 0)
        self.assertIn("E_REF_CONFLICT", err)
        self.assertIn("effective: main", err)
        self.assertIn("effective: v1", err)

    def test_shared_checkout_revisits_descendants_between_protected_scopes(self) -> None:
        leaf = self.create_repo("leaf")
        self.git(["branch", "dev"], leaf)
        shared = self.create_repo("shared", self.dependency(leaf))
        self.git(["branch", "dev"], shared)
        dut = self.create_repo("dut", '[workspace]\nsync_ref = "dev"\n' + self.dependency(shared))
        tb = self.create_repo("tb", self.dependency(shared, "dev"))
        top = self.prepare_top(
            self.dependency(dut) + "subtree_ref = true\n"
            + self.dependency(tb) + "subtree_ref = true\n",
        )
        code, _, err = self.invoke(["sync", "-w", str(top)])
        self.assertEqual(code, 1)
        self.assertIn("E_REF_CONFLICT", err)
        self.assertIn("top -> dut -> shared -> leaf  ref: main (effective: dev)", err)
        self.assertIn("top -> tb -> shared -> leaf  ref: main (effective: main)", err)

    def test_force_ref_selects_forced_dependency_tree(self) -> None:
        old = self.create_repo("old")
        new = self.create_repo("new")
        common = self.create_repo("common", self.dependency(old))
        self.git(["tag", "v1"], common)
        (common / "git_deps.toml").write_text(self.dependency(new), encoding="utf-8")
        self.git(["commit", "-am", "new dependency"], common)
        self.git(["tag", "v2"], common)
        mid = self.create_repo("mid", self.dependency(common, "v1"))
        top = self.prepare_top(self.dependency(mid) + self.dependency(common, "v2") + "force_ref = true\n")
        resolver = mgr.WorkspaceResolver(top, False)
        resolver.resolve()
        mgr.write_workspace_state(top, resolver)
        node = resolver.nodes[mgr.normalize_repository(str(common))]
        self.assertEqual(node.ref, "v2")
        self.assertEqual([r.ref for r in node.requests], ["v1", "v2"])
        self.assertTrue((top / "import/new").is_dir())
        self.assertFalse((top / "import/old").exists())
        self.assertIn("requested=v1,v2 -> v2", resolver.tree_text())
        with contextlib.redirect_stdout(io.StringIO()) as output:
            mgr.command_status(str(top))
        self.assertIn("requested=v1,v2 -> v2", output.getvalue())
        flat = top / ".git_repo" / "verbose.toml"
        code, _, err = self.invoke(["export-flat", "-w", str(top), "-o", str(flat), "--verbose"])
        self.assertEqual(code, 0, err)
        exported = tomllib.loads(flat.read_text(encoding="utf-8"))["repository"]
        common_entry = next(item for item in exported if item["ref"] == node.commit)
        self.assertEqual(common_entry["metadata"]["original_refs"], ["v1", "v2"])
        self.assertEqual(common_entry["metadata"]["resolved_from"], "v2")
        self.assertTrue(common_entry["metadata"]["force_ref"])
        # Removing the top override restores the ordinary version conflict.
        (top / "git_deps.toml").write_text(self.dependency(mid) + self.dependency(common, "v2"), encoding="utf-8")
        with self.assertRaises(mgr.RepoMgrError) as error:
            mgr.WorkspaceResolver(top, False).resolve()
        self.assertEqual(error.exception.code, "E_REF_CONFLICT")

    def test_local_link_uses_remote_manifest_and_protects_target(self) -> None:
        probe = self.work / "probe"
        try:
            probe.symlink_to(self.work, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege is not available")
            raise
        probe.unlink()
        bottom = self.create_repo("bottom")
        remote = self.create_repo("remote", self.dependency(bottom))
        local = self.work / "debug"
        self.git(["clone", str(remote), str(local)], self.work)
        (local / "git_deps.toml").write_text("invalid TOML [", encoding="utf-8")
        before = self.git(["rev-parse", "HEAD"], local)
        mid = self.create_repo("mid", self.dependency(remote))
        top = self.prepare_top(self.dependency(mid) + self.dependency(remote) + f"local_path = {json.dumps(str(local))}\n")
        resolver = mgr.WorkspaceResolver(top, False)
        resolver.resolve()
        mgr.write_workspace_state(top, resolver)
        link = top / "import/remote"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), local.resolve())
        self.assertTrue((top / "import/bottom").is_dir())
        mgr.WorkspaceResolver(top, False).resolve()
        self.assertEqual(self.git(["rev-parse", "HEAD"], local), before)
        self.assertEqual((local / "git_deps.toml").read_text(), "invalid TOML [")
        with self.assertRaises(mgr.RepoMgrError):
            mgr.command_switch(str(top), "main", False)
        with self.assertRaises(mgr.RepoMgrError):
            mgr.command_export_flat(str(top), "flat.toml")
        with self.assertRaises(mgr.RepoMgrError):
            mgr.command_forall(str(top), "git reset --hard", [], False, False)
        link.unlink()
        link.symlink_to(self.work / "missing", target_is_directory=True)
        with self.assertRaises(mgr.RepoMgrError) as error:
            mgr.WorkspaceResolver(top, False).resolve()
        self.assertEqual(error.exception.code, "E_LOCAL_LINK")

    def test_existing_checkout_is_not_replaced_by_link(self) -> None:
        remote = self.create_repo("remote")
        local = self.work / "debug"
        self.git(["clone", str(remote), str(local)], self.work)
        top = self.prepare_top(self.dependency(remote))
        mgr.WorkspaceResolver(top, False).resolve()
        existing = top / "import/remote"
        (existing / "keep.txt").write_text("untracked", encoding="utf-8")
        first = self.create_repo("first")
        (top / "git_deps.toml").write_text(self.dependency(first) + self.dependency(remote) + f"local_path = {json.dumps(str(local))}\n", encoding="utf-8")
        with self.assertRaises(mgr.RepoMgrError) as error:
            mgr.WorkspaceResolver(top, False).resolve()
        self.assertEqual(error.exception.code, "E_LOCAL_LINK")
        self.assertFalse((top / "import/first").exists())
        self.assertEqual((existing / "keep.txt").read_text(), "untracked")

    def test_remote_manifest_reads_commit_not_worktree(self) -> None:
        bottom = self.create_repo("bottom")
        remote = self.create_repo("remote", self.dependency(bottom))
        before = self.git(["rev-parse", "HEAD"], remote)
        (remote / "git_deps.toml").write_text("broken [", encoding="utf-8")
        commit, manifest = mgr.remote_manifest(str(remote), "main")
        self.assertEqual(commit, before)
        self.assertEqual(manifest["dependency"][0]["repository"], str(bottom))
        with self.assertRaises(mgr.RepoMgrError):
            mgr.remote_manifest(str(remote), "missing_ref")

    def test_invalid_overrides_and_conflicting_force_refs(self) -> None:
        with self.assertRaises(mgr.RepoMgrError):
            mgr.parse_dependencies({"dependency": [{"repository": "https://example.com/a.git", "ref": "main", "force_ref": "true"}]}, Path("git_deps.toml"))
        remote = self.create_repo("remote")
        top = self.prepare_top(self.dependency(remote, "v1") + "force_ref = true\n" + self.dependency(remote, "v2") + "force_ref = true\n")
        with self.assertRaises(mgr.RepoMgrError) as error:
            mgr.WorkspaceResolver(top, False).resolve()
        self.assertEqual(error.exception.code, "E_REF_CONFLICT")
        self.assertFalse((top / "import").exists())

    def test_workspace_discovery_priority_and_ambiguity(self) -> None:
        # Bound discovery to this temporary hierarchy, independent of outer repos.
        root = self.work / "project"
        child = root / "import/cpu"
        nested = child / "rtl"
        nested.mkdir(parents=True)
        (root / "git_deps.toml").write_text("")
        self.assertEqual(mgr.locate_workspace(None, nested), (root, "git_deps.toml"))
        (child / "git_deps.toml").write_text("")
        with self.assertRaisesRegex(mgr.RepoMgrError, "multiple git_deps"):
            mgr.locate_workspace(None, nested)
        (root / ".git_repo").mkdir()
        (root / ".git_repo/resolved.toml").write_text("")
        self.assertEqual(mgr.locate_workspace(None, nested), (root, ".git_repo/resolved.toml"))
        (child / ".git_repo").mkdir()
        (child / ".git_repo/resolved.toml").write_text("")
        with self.assertRaisesRegex(mgr.RepoMgrError, "multiple .git_repo"):
            mgr.locate_workspace(None, nested)
        self.assertEqual(mgr.locate_workspace(str(child), nested), (child, "--workspace"))
        with self.assertRaises(mgr.RepoMgrError):
            mgr.locate_workspace(str(root / "absent"), nested)
        with patch.object(Path, "is_file", return_value=False):
            with self.assertRaisesRegex(mgr.RepoMgrError, "no workspace found"):
                mgr.locate_workspace(None, nested)
        with patch.object(mgr, "run_git", side_effect=AssertionError("show-root must not invoke Git")):
            code, output, error = self.invoke(["show-root", "--workspace", str(nested)])
        self.assertEqual((code, error), (0, ""))
        self.assertIn(str(nested), output)
        self.assertFalse((nested / ".git_repo").exists())

    def test_workspace_option_aliases(self) -> None:
        commands = [[name] for name in ("show-root", "sync", "status", "graph", "export-flat")]
        commands += [["forall", "-c", "git status"], ["switch", "main"], ["tag", "v1"]]
        commands += [["admin", name] for name in ("policy-status", "policy-diff", "policy-apply", "lock-main", "audit")]
        commands += [["admin", name, "main"] for name in ("protect", "unprotect")]
        commands += [["admin", name, "r1"] for name in ("unlock-main", "release", "release-resume")]
        for command in commands:
            for flag in ("--workspace", "-w"):
                with self.subTest(command=command, flag=flag):
                    args = mgr.parse_args([*command, flag, str(self.work)])
                    self.assertEqual(args.workspace_root, str(self.work))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            mgr.parse_args(["status", "--top", str(self.work)])
        code, output, error = self.invoke(["show-root", "-w", str(self.work)])
        self.assertEqual((code, error), (0, ""))
        self.assertIn(str(self.work), output)

    def test_sync_from_subdirectory(self) -> None:
        import os
        top = self.work / "plain"
        nested = top / "rtl/sub"
        nested.mkdir(parents=True)
        (top / "git_deps.toml").write_text("")
        previous = Path.cwd()
        try:
            os.chdir(nested)
            code, output, error = self.invoke(["sync"])
            self.assertEqual((code, error), (0, ""))
            self.assertIn(f"root_dir: {top} (git_deps.toml)", output)
            self.assertEqual(self.invoke(["status"])[0], 0)
            self.assertIn(".git_repo/resolved.toml", self.invoke(["show-root"])[1])
        finally:
            os.chdir(previous)
        self.assertTrue((top / ".git_repo/resolved.toml").is_file())
        self.assertFalse((nested / ".git_repo").exists())

    def test_plain_top_inside_parent_git_workspace(self) -> None:
        parent = self.create_repo("parent")
        leaf = self.create_repo("leaf")
        top = parent / "local_workspace"
        top.mkdir()
        (top / "git_deps.toml").write_text(self.dependency(leaf), encoding="utf-8")
        parent_commit = self.git(["rev-parse", "HEAD"], parent)
        code, _, error = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, error), (0, ""))
        state = mgr.load_resolved(top)
        self.assertFalse(state["workspace"]["top_is_git"])
        self.assertEqual(state["workspace"]["top_commit"], "")
        self.assertEqual(state["workspace"]["top_repository"], "")
        self.assertEqual([name for name, _ in mgr.state_entries(top, state)], ["leaf"])
        self.assertEqual(self.invoke(["status", "--workspace", str(top)])[0], 0)
        self.assertIn("leaf", self.invoke(["graph", "--workspace", str(top), "--format", "tree"])[1])
        code, output, error = self.invoke(["forall", "--workspace", str(top), "-c", "git rev-parse --show-toplevel"])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("==> leaf", output)
        self.assertNotIn("==> local_workspace", output)
        self.assertEqual(self.invoke(["switch", "main", "--workspace", str(top)])[0], 0)
        checkout = top / "import/leaf"
        self.git(["config", "user.name", "Test"], checkout)
        self.git(["config", "user.email", "test@example.com"], checkout)
        self.assertEqual(self.invoke(["tag", "plain-test", "--workspace", str(top)])[0], 0)
        self.assertEqual(self.git(["tag", "--list", "plain-test"], parent), "")
        self.assertEqual(self.git(["rev-parse", "HEAD"], parent), parent_commit)
        self.assertFalse((top / ".git").exists())
        snapshot = top / "snapshot.toml"
        self.assertEqual(self.invoke(["export-flat", "--workspace", str(top), "-o", str(snapshot)])[0], 0)
        restored = parent / "restored"
        restored.mkdir()
        self.assertEqual(self.invoke(["sync", "--workspace", str(restored), "--flat", str(snapshot)])[0], 0)
        self.assertEqual(self.invoke(["status", "--workspace", str(restored)])[0], 0)

    def test_empty_plain_top_and_git_worktree_detection(self) -> None:
        top = self.work / "empty"
        top.mkdir()
        (top / "git_deps.toml").write_text("", encoding="utf-8")
        self.assertEqual(self.invoke(["sync", "--workspace", str(top)])[0], 0)
        self.assertEqual(self.invoke(["status", "--workspace", str(top)])[0], 0)
        repo = self.create_repo("repo")
        worktree = self.work / "worktree"
        self.git(["worktree", "add", "--detach", str(worktree)], repo)
        self.assertTrue(mgr.is_git_root(worktree))
        (worktree / "subdir").mkdir()
        self.assertFalse(mgr.is_git_root(worktree / "subdir"))

    def test_template_without_git_and_no_overwrite(self) -> None:
        with patch.object(mgr, "run_git", side_effect=AssertionError("unexpected Git")):
            previous = Path.cwd()
            try:
                import os
                os.chdir(self.work)
                code, _, stderr = self.invoke(["template"])
            finally:
                os.chdir(previous)
            self.assertEqual((code, stderr), (0, ""))
            output = self.work / "git_deps.toml"
            original = output.read_bytes()
            self.assertEqual(mgr.parse_dependencies(tomllib.loads(original.decode()), output), ())
            self.assertIsNone(mgr.parse_workspace_sync_ref(tomllib.loads(original.decode()), output))
            self.assertNotIn(b"[workspace]", original)
            self.assertNotIn(b"sync_ref =", original)
            self.assertNotIn(b"subtree_ref =", original)
            code, _, stderr = self.invoke(["template", "-o", str(output)])
            self.assertEqual(code, 1)
            self.assertIn("E_OUTPUT_EXISTS", stderr)
            self.assertEqual(output.read_bytes(), original)
            custom = self.work / "nested/example.toml"
            self.assertEqual(self.invoke(["template", "-o", str(custom)])[0], 0)
            self.assertEqual(custom.read_bytes(), original)

    def test_missing_child_manifest_is_leaf(self) -> None:
        leaf = self.create_repo("leaf")
        self.git(["rm", "git_deps.toml"], leaf)
        self.git(["commit", "-q", "-m", "Remove optional leaf manifest"], leaf)
        empty = self.create_repo("empty")
        top = self.prepare_top(self.dependency(leaf) + self.dependency(empty))
        code, stdout, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("synced 2", stdout)
        self.assertFalse((top / "import/leaf/git_deps.toml").exists())
        self.assertTrue((top / "import/empty/git_deps.toml").is_file())
        self.assertTrue((top / ".git_repo/resolved.toml").is_file())
        (top / "git_deps.toml").unlink()
        self.assertIn("E_MANIFEST_MISSING", self.invoke(["sync", "--workspace", str(top)])[2])

    def test_invalid_child_manifest_still_fails(self) -> None:
        leaf = self.create_repo("invalid", "[broken")
        top = self.prepare_top(self.dependency(leaf))
        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual(code, 1)
        self.assertIn("E_TOML", stderr)
        self.assertFalse((top / ".git_repo/resolved.toml").exists())
        with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(mgr.RepoMgrError, "failed to read"):
                mgr.read_toml(leaf / "git_deps.toml", "manifest", missing_ok=True)

    def test_sync_deduplicates_tree_and_exports_flat_snapshot(self) -> None:
        common = self.create_repo("common_ip")
        alu = self.create_repo("alu", self.dependency(common))
        lsu = self.create_repo("lsu")
        cpu = self.create_repo(
            "cpu",
            self.dependency(common) + self.dependency(alu) + self.dependency(lsu),
        )
        dma = self.create_repo("dma")
        npu = self.create_repo("npu", self.dependency(dma))
        top = self.prepare_top(
            self.dependency(common) + self.dependency(cpu) + self.dependency(npu),
        )

        code, stdout, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("synced 6 imported repository(s)", stdout)
        self.assertTrue((top / "import" / "common_ip" / ".git").exists())
        self.assertTrue((top / "import" / "alu" / ".git").exists())
        self.assertFalse((top / "import" / "cpu" / "import").exists())

        tree = (top / ".git_repo" / "tree.txt").read_text(encoding="utf-8")
        self.assertIn("├── common_ip", tree)
        self.assertIn("│   ├── common_ip [shared]", tree)
        self.assertIn("└── npu", tree)

        code, stdout, stderr = self.invoke(["status", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("Git Repository Status", stdout)
        self.assertIn("import/common_ip", stdout)
        self.assertIn("7 repositories", stdout)
        self.assertIn("7 clean", stdout)

        flat = top / "git_deps_flat.toml"
        code, _, stderr = self.invoke(["export-flat", "--workspace", str(top), "-o", str(flat)])
        self.assertEqual((code, stderr), (0, ""))
        snapshot = tomllib.loads(flat.read_text(encoding="utf-8"))
        self.assertEqual(len(snapshot["repository"]), 6)
        for item in snapshot["repository"]:
            self.assertRegex(item["ref"], r"^[0-9a-f]{40}$")
            self.assertNotIn("commit", item)
            self.assertNotIn("checkout", item)
            self.assertNotIn("metadata", item)

    def test_status_table_and_details(self) -> None:
        common = self.create_repo("common")
        missing = self.create_repo("missing")
        top = self.prepare_top(self.dependency(common) + self.dependency(missing))
        self.assertEqual(self.invoke(["sync", "--workspace", str(top)])[0], 0)
        checkout = top / "import" / "common"
        self.git(["tag", "v1.2.0"], checkout)
        (checkout / "README.txt").write_text("modified\n", encoding="utf-8")
        (checkout / "new_note.md").write_text("note\n", encoding="utf-8")
        missing_checkout = top / "import" / "missing"
        original_is_dir = Path.is_dir
        with patch.object(Path, "is_dir", lambda path: False if path == missing_checkout else original_is_dir(path)):
            code, stdout, stderr = self.invoke(["status", "--workspace", str(top)])
        self.assertEqual((code, stderr), (1, ""))
        self.assertIn(f"Workspace: {top.as_posix()}", stdout)
        self.assertIn("v1.2.0", stdout)
        self.assertIn("3 repositories", stdout)
        for value in ("1 clean", "1 dirty", "1 missing", "DIRTY   import/common",
                      " M README.txt", "?? new_note.md", "MISSING import/missing",
                      f"Expected: {missing}", "Ref: main",
                      "HW Tool: Sync Git Repositories..."):
            self.assertIn(value, stdout)
        original_is_git_root = mgr.is_git_root
        with patch.object(mgr, "is_git_root", side_effect=lambda path: False if path == missing_checkout else original_is_git_root(path)):
            code, stdout, _ = self.invoke(["status", "--workspace", str(top)])
        self.assertEqual(code, 1)
        self.assertIn("ERROR   import/missing", stdout)
        self.assertIn("1 error", stdout)

    def test_normalizes_ssh_and_http_repository_urls(self) -> None:
        expected = "remote:git.example.com/dmg/common_ip"
        repositories = (
            "git@git.example.com:dmg/common_ip.git",
            "ssh://git@git.example.com/dmg/common_ip.git",
            "https://git.example.com/dmg/common_ip.git",
            "http://git.example.com/dmg/common_ip/",
        )

        self.assertEqual({mgr.normalize_repository(repository) for repository in repositories}, {expected})
        self.assertNotEqual(
            mgr.normalize_repository("https://mirror.example.com/dmg/common_ip.git"),
            expected,
        )

    def test_normalizes_file_url_and_absolute_path(self) -> None:
        common = self.create_repo("common_ip")
        top = self.prepare_top(self.dependency(common.as_uri()) + self.dependency(common))

        self.assertEqual(mgr.normalize_repository(common.as_uri()), mgr.normalize_repository(str(common)))

        code, stdout, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("synced 1 imported repository(s)", stdout)
        self.assertEqual(len(list((top / "import").iterdir())), 1)

    def test_reports_ref_conflict_with_dependency_paths(self) -> None:
        common = self.create_repo("common_ip")
        self.git(["tag", "v1.0"], common)
        cpu = self.create_repo("cpu", self.dependency(common, "main"))
        npu = self.create_repo("npu", self.dependency(common, "v1.0"))
        top = self.prepare_top(self.dependency(cpu) + self.dependency(npu))

        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual(code, 1)
        self.assertIn("ERROR [E_REF_CONFLICT]", stderr)
        self.assertIn("top -> cpu -> common_ip  ref: main", stderr)
        self.assertIn("top -> npu -> common_ip  ref: v1.0", stderr)

    def test_reports_recursive_dependency_cycle(self) -> None:
        cpu = self.create_repo("cpu")
        alu = self.create_repo("alu", self.dependency(cpu))
        (cpu / "git_deps.toml").write_text(self.dependency(alu), encoding="utf-8")
        self.git(["add", "git_deps.toml"], cpu)
        self.git(["commit", "-q", "-m", "add alu dependency"], cpu)
        top = self.prepare_top(self.dependency(cpu))

        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual(code, 1)
        self.assertIn("ERROR [E_DEPENDENCY_CYCLE]", stderr)
        self.assertIn("cycle: cpu -> alu -> cpu", stderr)

    def test_requires_explicit_checkout_name_for_basename_collision(self) -> None:
        common_a = self.create_repo("a/common_ip")
        common_b = self.create_repo("b/common_ip")
        top = self.prepare_top(self.dependency(common_a) + self.dependency(common_b))

        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual(code, 1)
        self.assertIn("ERROR [E_CHECKOUT_NAME_CONFLICT]", stderr)
        self.assertIn("add a unique [[checkout]] name", stderr)

    def test_top_checkout_override_resolves_basename_collision(self) -> None:
        common_a = self.create_repo("a/common_ip")
        common_b = self.create_repo("b/common_ip")
        manifest = (
            self.dependency(common_a)
            + self.dependency(common_b)
            + "\n[[checkout]]\n"
            + f"repository = {json.dumps(str(common_b))}\n"
            + 'name = "vendor_common_ip"\n'
        )
        top = self.prepare_top(manifest)

        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))
        self.assertTrue((top / "import" / "common_ip").is_dir())
        self.assertTrue((top / "import" / "vendor_common_ip").is_dir())
        flat = top / ".git_repo" / "flat.toml"
        self.assertEqual(self.invoke(["export-flat", "-w", str(top), "-o", str(flat)])[0], 0)
        entries = tomllib.loads(flat.read_text(encoding="utf-8"))["repository"]
        self.assertNotIn("name", entries[0])
        self.assertEqual(entries[1]["name"], "vendor_common_ip")
        self.assertEqual(mgr.read_flat_snapshot(flat)["repositories"][1]["checkout"], "import/vendor_common_ip")

    def test_flat_branch_tag_and_legacy_snapshot_round_trip(self) -> None:
        dma = self.create_repo("dma", "[invalid tree manifest")
        fixed = self.create_repo("fixed")
        first = self.git(["rev-parse", "HEAD"], dma)
        fixed_commit = self.git(["rev-parse", "HEAD"], fixed)
        self.git(["tag", "-a", "v1.2.0", "-m", "fixed version"], fixed)
        top = self.work / "workspace"
        top.mkdir()
        workspace = ["-w", str(top)]
        manual = self.work / "manual.toml"
        manual.write_text(
            '[workspace]\nschema_version = 1\ntop_name = "workspace"\n'
            'top_repository = ""\ntop_commit = ""\ntop_is_git = false\n'
            '[remote.soc]\n' + f'url = "{dma.parent.as_uri()}"\n'
            '[[repository]]\nrepository = "dma"\nref = "main"\n'
            'metadata.checkout = "../unused"\nmetadata.resolved_from = "unused"\n'
            '[[repository]]\nrepository = "fixed"\nref = "v1.2.0"\n',
            encoding="utf-8",
        )
        code, _, err = self.invoke(["sync", "--flat", str(manual), *workspace])
        self.assertEqual(code, 0, err)
        checkout = top / "import/dma"
        self.assertEqual(self.git(["rev-parse", "HEAD"], checkout), first)
        self.assertEqual(self.git(["rev-parse", "HEAD"], top / "import/fixed"), fixed_commit)
        legacy = self.work / "legacy.toml"
        legacy.write_text(mgr.state_to_toml(mgr.load_resolved(top)), encoding="utf-8")

        self.git(["commit", "--allow-empty", "-m", "Advance DMA"], dma)
        later = self.git(["rev-parse", "HEAD"], dma)
        self.git(["fetch", "origin", "main"], checkout)
        self.git(["checkout", "--detach", later], checkout)
        flat = self.work / "exported.toml"
        code, _, err = self.invoke(["export-flat", "-o", str(flat), *workspace])
        self.assertEqual(code, 0, err)
        snapshot = tomllib.loads(flat.read_text(encoding="utf-8"))
        self.assertEqual(snapshot["remote"]["r1"]["url"], dma.parent.as_uri())
        self.assertEqual(snapshot["repository"], [
            {"repository": "dma", "ref": first},
            {"repository": "fixed", "ref": fixed_commit},
        ])
        verbose = self.work / "verbose.toml"
        code, _, err = self.invoke(["export-flat", "-o", str(verbose), "--verbose", *workspace])
        self.assertEqual(code, 0, err)
        item = tomllib.loads(verbose.read_text(encoding="utf-8"))["repository"][0]
        self.assertEqual(item["ref"], first)
        self.assertEqual(item["metadata"]["resolved_from"], "main")
        self.assertEqual(item["metadata"]["checkout"], "import/dma")
        self.assertEqual(item["metadata"]["commit_log"], "initial")
        self.assertEqual(item["metadata"]["author"], "Git Repo Mgr Test")
        self.assertRegex(item["metadata"]["committed_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertNotIn("test@example.com", verbose.read_text(encoding="utf-8"))

        for manifest, expected in ((flat, first), (manual, later), (legacy, first), (verbose, first)):
            with self.subTest(manifest=manifest.name):
                code, _, err = self.invoke(["sync", "--flat", str(manifest), *workspace])
                self.assertEqual(code, 0, err)
                self.assertEqual(self.git(["rev-parse", "HEAD"], checkout), expected)

    def test_flat_requires_qualified_ref_for_same_named_branch_and_tag(self) -> None:
        repo = self.create_repo("dma")
        tagged = self.git(["rev-parse", "HEAD"], repo)
        self.git(["tag", "main"], repo)
        self.git(["commit", "--allow-empty", "-m", "Advance branch"], repo)
        branch = self.git(["rev-parse", "HEAD"], repo)
        top = self.work / "workspace"
        top.mkdir()
        manifest = self.work / "flat.toml"
        for ref, expected in (("main", None), ("refs/heads/main", branch), ("refs/tags/main", tagged)):
            with self.subTest(ref=ref):
                manifest.write_text(
                    '[workspace]\nschema_version = 1\ntop_name = "workspace"\n'
                    'top_repository = ""\ntop_commit = ""\ntop_is_git = false\n'
                    f'[[repository]]\nrepository = "{repo.as_uri()}"\nref = "{ref}"\n',
                    encoding="utf-8",
                )
                code, _, err = self.invoke(["sync", "--flat", str(manifest), "-w", str(top)])
                checkout = top / "import/dma"
                if expected is None:
                    self.assertEqual(code, 1)
                    self.assertIn("E_REF_KIND", err)
                    self.assertFalse(checkout.exists())
                else:
                    self.assertEqual(code, 0, err)
                    self.assertEqual(self.git(["rev-parse", "HEAD"], checkout), expected)

    def test_flat_export_round_trips_multiple_url_prefixes(self) -> None:
        urls = [
            "https://example.com/soc/dma.git",
            "https://example.com/soc/uart.git",
            "git@example.com:vendor/pcie.git",
            "git@example.com:vendor/ethernet.git",
            "https://example.net/libs/timer.git",
        ]
        state = {
            "workspace": {"schema_version": 1, "top_name": "workspace", "top_repository": "", "top_commit": ""},
            "repositories": [
                {"name": mgr.repository_basename(url), "repository": url, "commit": "1" * 40}
                for url in urls
            ],
        }
        flat = self.work / "flat.toml"
        flat.write_text(mgr.flat_to_toml(self.work, state), encoding="utf-8")
        data = tomllib.loads(flat.read_text(encoding="utf-8"))
        self.assertEqual(len(data["remote"]), 2)
        for item in data["repository"][:-1]:
            self.assertIn(item["remote"], data["remote"])
        self.assertEqual(data["repository"][-1]["repository"], urls[-1])
        self.assertNotIn("remote", data["repository"][-1])
        entries = mgr.read_flat_snapshot(flat)["repositories"]
        self.assertEqual([entry["repository"] for entry in entries], urls)

    def test_flat_snapshot_restores_a_new_top_checkout(self) -> None:
        common = self.create_repo("common_ip")
        top = self.prepare_top(self.dependency(common))
        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))
        flat = top / "git_deps_flat.toml"
        code, _, stderr = self.invoke(["export-flat", "--workspace", str(top), "-o", str(flat)])
        self.assertEqual((code, stderr), (0, ""))

        restored = self.work / "restored_top"
        subprocess.run(["git", "clone", "-q", str(top), str(restored)], check=True)
        code, _, stderr = self.invoke(
            ["sync", "--workspace", str(restored), "--flat", str(flat)],
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertTrue((restored / "import" / "common_ip" / ".git").exists())

    def test_switch_dry_run_and_tag_cover_every_checkout(self) -> None:
        common = self.create_repo("common_ip")
        top = self.prepare_top(self.dependency(common))
        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))

        code, stdout, stderr = self.invoke(["switch", "main", "--workspace", str(top), "--dry-run"])
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("[plan] top: switch to main", stdout)
        self.assertIn("[plan] common_ip: switch to main", stdout)

        code, _, stderr = self.invoke(["tag", "integration_r1", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(self.git(["tag", "--list", "integration_r1"], top), "integration_r1")
        self.assertEqual(
            self.git(["tag", "--list", "integration_r1"], top / "import" / "common_ip"),
            "integration_r1",
        )

    def test_forall_runs_in_selected_checkout_and_supports_dry_run(self) -> None:
        common = self.create_repo("common_ip")
        top = self.prepare_top(self.dependency(common))
        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))

        code, stdout, stderr = self.invoke(
            ["forall", "-c", "git rev-parse --show-prefix", "common_ip", "--workspace", str(top)],
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("==> common_ip (import/common_ip)", stdout)
        self.assertNotIn("==> top (.)", stdout)

        code, stdout, stderr = self.invoke(
            ["forall", "-c", "git status --short", "--workspace", str(top), "--dry-run"],
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("[plan] top (.): git status --short", stdout)
        self.assertIn("[plan] common_ip (import/common_ip): git status --short", stdout)

    def test_admin_policy_lock_release_resume_and_audit(self) -> None:
        FakeProviderClient.applied = []
        FakeProviderClient.restored = []
        common = self.create_repo("common_ip")
        top = self.prepare_top(self.dependency(common))
        code, _, stderr = self.invoke(["sync", "--workspace", str(top)])
        self.assertEqual((code, stderr), (0, ""))

        state_path = top / ".git_repo" / "resolved.toml"
        state = tomllib.loads(state_path.read_text(encoding="utf-8"))
        state["workspace"]["top_repository"] = "https://github.example/company/top.git"
        state["repository"][0]["repository"] = "https://github.example/company/common_ip.git"
        state_path.write_text(mgr.state_to_toml({"workspace": state["workspace"], "repositories": state["repository"]}), encoding="utf-8")

        config = top / "git_repo_admin.toml"
        config.write_text(
            "[policy]\n"
            "branch = \"main\"\n"
            "baseline_mode = \"integration-only\"\n\n"
            "[[provider]]\n"
            "name = \"github\"\n"
            "type = \"github\"\n"
            "host = \"github.example\"\n"
            "api_url = \"https://api.github.example\"\n"
            "token_env = \"GIT_REPO_TEST_TOKEN\"\n"
            "github_users = [\"release-bot\"]\n",
            encoding="utf-8",
        )
        self.git(["add", "git_repo_admin.toml"], top)
        self.git(["commit", "-q", "-m", "add admin config"], top)

        with patch.dict("os.environ", {"GIT_REPO_TEST_TOKEN": "token"}), patch.object(
            mgr,
            "provider_client",
            side_effect=lambda provider: FakeProviderClient(provider),
        ):
            code, stdout, stderr = self.invoke(["admin", "policy-status", "--workspace", str(top)])
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn("[provider] github: github as release-bot", stdout)
            self.assertIn("[ok] top: github main integration-only", stdout)

            code, _, stderr = self.invoke(["admin", "policy-diff", "--workspace", str(top)])
            self.assertEqual((code, stderr), (0, ""))

            code, stdout, stderr = self.invoke(
                ["admin", "protect", "main", "--workspace", str(top)],
            )
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn("top: main -> integration-only", stdout)
            self.assertEqual(len(FakeProviderClient.applied), 2)

            code, stdout, stderr = self.invoke(
                ["admin", "unprotect", "main", "--workspace", str(top)],
            )
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn("top: removed main protection", stdout)
            self.assertEqual(len(FakeProviderClient.restored), 2)

            code, stdout, stderr = self.invoke(
                ["admin", "lock-main", "--workspace", str(top), "--lock-id", "test_lock"],
            )
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn("lock_id: test_lock", stdout)
            self.assertEqual(len(FakeProviderClient.applied), 4)
            self.assertTrue((top / ".git_repo" / "admin" / "locks" / "test_lock.json").is_file())

            code, _, stderr = self.invoke(["admin", "unlock-main", "test_lock", "--workspace", str(top)])
            self.assertEqual((code, stderr), (0, ""))
            self.assertEqual(len(FakeProviderClient.restored), 4)

            code, _, stderr = self.invoke(["admin", "release", "release_r1", "--workspace", str(top)])
            self.assertEqual((code, stderr), (0, ""))
            self.assertTrue((top / ".git_repo" / "admin" / "releases" / "release_r1.json").is_file())
            self.assertEqual(self.git(["tag", "--list", "release_r1"], top), "release_r1")

            code, _, stderr = self.invoke(["admin", "release-resume", "release_r1", "--workspace", str(top)])
            self.assertEqual((code, stderr), (0, ""))
            code, stdout, stderr = self.invoke(["admin", "audit", "--workspace", str(top)])
            self.assertEqual((code, stderr), (0, ""))
            self.assertIn('"operation": "release"', stdout)


if __name__ == "__main__":
    unittest.main()
