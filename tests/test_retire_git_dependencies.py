import hashlib
import json
from pathlib import Path
import subprocess
import sys

from test_icontext import Fixture, REPO, document
from knowledge_writer import FINAL, KnowledgeError
from retire_git_dependencies import backup_submodules, submodule_paths


class SubmoduleBackupTests(Fixture):
    module = "vendor/fixture"

    def commit(self, path, message):
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", message, cwd=path)
        return self.git("rev-parse", "HEAD", cwd=path).decode().strip()

    def initialize_submodule(self):
        self.init_git()
        seed = self.directory / "child-origin"
        seed.mkdir()
        self.git("init", "-b", "main", cwd=seed)
        input_file = seed / "child.txt"
        input_file.write_text("original pin")
        self.git("add", "child.txt", cwd=seed)
        original = self.commit(seed, "original child")
        input_file.write_text("updated pin")
        self.git("add", "child.txt", cwd=seed)
        updated = self.commit(seed, "updated child")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", str(seed), self.module)
        child = self.project / self.module
        self.git("checkout", "--detach", original, cwd=child)
        self.git("add", self.module)
        self.commit(self.project, "add pinned child")
        return child, original, updated

    def test_restores_child_worktree_index_and_both_parent_gitlinks(self):
        child, original, updated = self.initialize_submodule()
        self.git("checkout", "--detach", updated, cwd=child)
        self.git("branch", "child-local-only", cwd=child)
        self.git("add", self.module)
        (child / "child.txt").write_text("staged child edit")
        self.git("add", "child.txt", cwd=child)
        (child / "child.txt").write_text("working child edit")

        destination = self.directory / "submodules"
        self.assertEqual(submodule_paths(self.project), [self.module])
        records = backup_submodules(self.project, [self.module], destination)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["path"], self.module)
        self.assertEqual(records[0]["parent_gitlinks"], {"head": original, "index": updated})
        slot = destination / records[0]["backup_path"]
        metadata = json.loads((slot / "manifest.json").read_text())
        self.assertEqual(metadata["git"]["refs"]["refs/heads/child-local-only"], updated)
        self.assertTrue(metadata["git"]["staged_state_verified"])
        self.assertEqual((slot / "workspace/child.txt").read_text(), "working child edit")
        self.assertEqual((child / "child.txt").read_text(), "working child edit")
        self.assertEqual(self.git("show", ":child.txt", cwd=child), b"staged child edit")
        restored = self.directory / "restore"
        self.git("clone", "--no-checkout", "--no-local", str(slot / "source.bundle"), str(restored), cwd=self.directory)
        self.git("cat-file", "-e", original + "^{commit}", cwd=restored)
        self.git("cat-file", "-e", updated + "^{commit}", cwd=restored)

    def test_parent_inventory_keeps_head_gitlink_when_removal_is_staged(self):
        self.initialize_submodule()
        self.git("rm", "--cached", self.module)
        self.assertEqual(submodule_paths(self.project), [self.module])

    def test_uninitialized_child_blocks_backup(self):
        self.initialize_submodule()
        self.git("submodule", "deinit", "--force", "--", self.module)
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "未初始化"):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_untracked_child_inputs_block_backup(self):
        child, _, _ = self.initialize_submodule()
        (child / "local-input.txt").write_text("needs explicit coverage")
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "unreviewed_untracked_files"):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_bundle_must_contain_the_parent_index_commit(self):
        self.initialize_submodule()
        missing = "1" * 40
        self.git("update-index", "--cacheinfo", f"160000,{missing},{self.module}")
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "父仓库引用的提交"):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_bundle_must_contain_gitlink_from_retained_side_branch(self):
        self.initialize_submodule()
        missing = "2" * 40
        self.git("checkout", "-b", "previous-release")
        self.git("update-index", "--cacheinfo", f"160000,{missing},{self.module}")
        self.commit(self.project, "record release child")
        self.git("checkout", "main")
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "父仓库引用的提交.*" + missing):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_bundle_must_contain_gitlink_from_earlier_history(self):
        self.initialize_submodule()
        missing = "3" * 40
        self.git("update-index", "--cacheinfo", f"160000,{missing},{self.module}")
        self.commit(self.project, "older child pin")
        self.git("add", self.module)
        self.commit(self.project, "restore current child pin")
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "父仓库引用的提交.*" + missing):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_inventory_finds_child_path_exclusive_to_retained_side_branch(self):
        self.init_git()
        self.git("checkout", "-b", "previous-release")
        self.git("update-index", "--add", "--cacheinfo", "160000," + "4" * 40 + "," + self.module)
        self.commit(self.project, "record release-only module")
        self.git("checkout", "main")
        self.assertEqual(submodule_paths(self.project), [self.module])
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "未初始化"):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_restores_nested_child_from_its_own_bundle(self):
        child, _, _ = self.initialize_submodule()
        seed = self.directory / "grandchild-origin"
        seed.mkdir()
        self.git("init", "-b", "main", cwd=seed)
        (seed / "grandchild.txt").write_text("nested working file")
        self.git("add", "grandchild.txt", cwd=seed)
        pin = self.commit(seed, "nested sources")
        module = "nested/grandchild"
        self.git("-c", "protocol.file.allow=always", "submodule", "add", str(seed), module, cwd=child)
        self.commit(child, "add nested module")
        self.git("add", self.module)

        destination = self.directory / "submodules"
        outer = backup_submodules(self.project, [self.module], destination)
        child_backup = destination / outer[0]["backup_path"]
        metadata = json.loads((child_backup / "manifest.json").read_text())
        nested = metadata["submodules"][0]
        self.assertEqual(nested["path"], module)
        self.assertEqual(nested["parent_gitlinks"], {"head": pin, "index": pin})
        saved = child_backup / "submodules" / nested["backup_path"]
        self.assertEqual((saved / "workspace/grandchild.txt").read_text(), "nested working file")
        restored = self.directory / "restore-nested"
        self.git("clone", "--no-checkout", "--no-local", str(saved / "source.bundle"), str(restored), cwd=self.directory)
        self.git("cat-file", "-e", pin + "^{commit}", cwd=restored)

    def setup_lfs_attribute(self, child):
        self.git("config", "filter.lfs.process", "", cwd=child)
        self.git("config", "filter.lfs.clean", "cat", cwd=child)
        self.git("config", "filter.lfs.required", "false", cwd=child)
        (child / ".gitattributes").write_text("child.txt filter=lfs\n")

    def test_partial_clone_blocks_the_child(self):
        child, _, _ = self.initialize_submodule()
        destination = self.directory / "submodules"
        self.git("config", "remote.origin.promisor", "true", cwd=child)
        with self.assertRaisesRegex(KnowledgeError, "按需下载"):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_lfs_attribute_without_pointer_can_be_backed_up(self):
        child, _, _ = self.initialize_submodule()
        self.setup_lfs_attribute(child)
        self.git("add", ".gitattributes", cwd=child)
        self.commit(child, "annotate a file stored as an ordinary Git blob")
        destination = self.directory / "submodules"
        records = backup_submodules(self.project, [self.module], destination)
        self.assertTrue(records[0]["git_verified"])

    def test_lfs_pointer_requires_local_object_and_keeps_verified_copy(self):
        child, _, _ = self.initialize_submodule()
        self.setup_lfs_attribute(child)
        payload = b"local child LFS content"
        oid = hashlib.sha256(payload).hexdigest()
        (child / "child.txt").write_text(
            f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(payload)}\n"
        )
        self.git("add", ".gitattributes", "child.txt", cwd=child)
        self.commit(child, "reference unavailable LFS object")
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "lfs_object_missing:"):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

        git_dir = self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=child)
        source = Path(git_dir.decode().strip()) / "lfs/objects" / oid[:2] / oid[2:4] / oid
        source.parent.mkdir(parents=True)
        source.write_bytes(payload)
        records = backup_submodules(self.project, [self.module], destination)
        self.assertEqual(records[0]["lfs_objects_verified"], 1)
        slot = destination / records[0]["backup_path"]
        metadata = json.loads((slot / "manifest.json").read_text())
        stored = metadata["lfs"]["objects"][0]
        self.assertEqual(stored["oid"], oid)
        self.assertEqual((slot / "lfs" / stored["path"]).read_bytes(), payload)

    def test_unrelated_git_directory_is_outside_the_authorized_submodule(self):
        child, _, _ = self.initialize_submodule()
        unrelated = self.directory / "child-origin"
        self.git("config", "core.worktree", str(child), cwd=unrelated)
        (child / ".git").write_text(f"gitdir: {unrelated / '.git'}\n")
        self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=child).decode().strip(), str(child))
        destination = self.directory / "submodules"
        with self.assertRaisesRegex(KnowledgeError, "Git 元数据不属于当前工程"):
            backup_submodules(self.project, [self.module], destination)
        self.assertFalse(destination.exists())

    def test_finalize_cli_records_verified_submodules_in_published_snapshot(self):
        _, original, _ = self.initialize_submodule()
        candidate = self.directory / "final-candidate.json"
        candidate.write_text(json.dumps(document(FINAL)))
        destination = self.directory / "verified"
        destination.mkdir()

        def cli(*options):
            result = subprocess.run(
                [sys.executable, "-B", str(REPO / "tools/archive_cli.py"), "--state-dir", str(self.state),
                 "finalize", "--project", str(self.project), *options],
                capture_output=True, text=True, cwd=self.directory,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        cli("--mode", "close", "--candidate", str(candidate))
        result = cli("--mode", "retire", "--backup-dir", str(destination), "--include-submodules",
                     "--history-reviewed", "--dependencies-reviewed")
        self.assertEqual(result["status"], "READY_TO_RETIRE")
        self.assertEqual(result["backup"]["submodules_verified"], 1)
        slot = Path(result["backup"]["path"])
        stored = json.loads((slot / "manifest.json").read_text())
        child = stored["submodules"][0]
        self.assertEqual(child["parent_gitlinks"], {"head": original, "index": original})
        self.assertTrue((slot / "submodules" / child["backup_path"] / "source.bundle").is_file())
