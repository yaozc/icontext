import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

from knowledge_writer import KnowledgeError
from retire_lfs import backup_lfs


class RetireLfsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="icontext-lfs-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.snapshot = self.root / "lfs"
        self.git("init", "-b", "main")
        (self.project / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")

    def git(self, *args, project=None):
        path = self.project if project is None else project
        return subprocess.check_output(
            [
                "git", "-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                "-c", "core.hooksPath=/dev/null", "-c", "filter.lfs.clean=", "-c", "filter.lfs.required=false",
                *args,
            ],
            stderr=subprocess.DEVNULL, env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull},
        )

    def add_pointer(self, relative, data, *, cache=True, store="lfs"):
        oid = hashlib.sha256(data).hexdigest()
        path = self.project / relative
        path.write_bytes(f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n".encode())
        if cache:
            stored = self.project / ".git" / store / "objects" / oid[:2] / oid[2:4] / oid
            stored.parent.mkdir(parents=True, exist_ok=True)
            stored.write_bytes(data)
        return oid

    def commit_file(self, relative, data):
        oid = self.add_pointer(relative, data)
        self.git("add", relative, ".gitattributes")
        self.git("commit", "-m", f"record {relative}")
        return oid

    def test_refs_history_staged_and_working_pointers_restore_without_lfs_client(self):
        oldest = self.commit_file("file.bin", b"history still reachable from main")
        alternate_head = self.git("rev-parse", "HEAD").strip().decode()
        self.git("branch", "old")
        current = self.commit_file("file.bin", b"current Git pointer")
        staged = self.add_pointer("file.bin", b"staged pointer")
        self.git("add", "file.bin")
        working = self.add_pointer("file.bin", b"working tree pointer")
        before = (self.project / "file.bin").read_bytes()

        manifest = backup_lfs(self.project, self.snapshot, ["file.bin"])

        self.assertTrue(manifest["verified"])
        self.assertEqual(manifest["source_refs"]["refs/heads/old"], alternate_head)
        self.assertEqual(manifest["working_paths_examined"], 1)
        self.assertEqual(manifest["working_pointers"], 1)
        self.assertEqual({entry["oid"] for entry in manifest["objects"]}, {oldest, current, staged, working})
        for entry in manifest["objects"]:
            restored = self.snapshot / entry["path"]
            content = restored.read_bytes()
            self.assertEqual(len(content), entry["size"])
            self.assertEqual(hashlib.sha256(content).hexdigest(), entry["oid"])
        destination = self.root / "restore"
        destination.mkdir()
        self.git("init", project=destination)
        shutil.copytree(self.snapshot / "objects", destination / ".git/lfs/objects")
        original_pointer = self.git("show", "old:file.bin").splitlines()[1].removeprefix(b"oid sha256:").decode()
        self.assertEqual(original_pointer, oldest)
        self.assertEqual(
            (destination / ".git/lfs/objects" / oldest[:2] / oldest[2:4] / oldest).read_bytes(),
            b"history still reachable from main",
        )
        self.assertEqual((self.project / "file.bin").read_bytes(), before)

    def test_missing_old_object_blocks_even_if_current_object_exists(self):
        missing = self.commit_file("file.bin", b"removed local cache")
        (self.project / ".git/lfs/objects" / missing[:2] / missing[2:4] / missing).unlink()
        self.commit_file("file.bin", b"current")
        with self.assertRaisesRegex(KnowledgeError, "lfs_object_missing.*" + missing):
            backup_lfs(self.project, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_corrupt_local_cache_blocks_even_with_matching_size(self):
        oid = self.commit_file("file.bin", b"expected")
        path = self.project / ".git/lfs/objects" / oid[:2] / oid[2:4] / oid
        path.write_bytes(b"tampered")
        with self.assertRaisesRegex(KnowledgeError, "lfs_object_checksum_mismatch.*" + oid):
            backup_lfs(self.project, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_lfs_storage_inside_git_common_directory(self):
        self.git("config", "lfs.storage", "custom-cache")
        oid = self.add_pointer("file.bin", b"custom local cache", store="custom-cache")
        self.git("add", "file.bin")
        self.git("commit", "-m", "custom")
        manifest = backup_lfs(self.project, self.snapshot)
        self.assertEqual([entry["oid"] for entry in manifest["objects"]], [oid])

    def test_extended_pointer_is_reported_as_unverified(self):
        oid = self.add_pointer("file.bin", b"requires an extension")
        extended = self.project / "file.bin"
        initial = extended.read_bytes()
        extended.write_bytes(initial.replace(b"oid sha256:", f"ext-0-test sha256:{oid}\noid sha256:".encode(), 1))
        self.git("add", "file.bin")
        self.git("commit", "-m", "extended pointer")
        with self.assertRaisesRegex(KnowledgeError, "lfs_pointer_unsupported"):
            backup_lfs(self.project, self.snapshot)

    def test_detached_head_preserves_pointer_without_branch_ref(self):
        main = self.commit_file("file.bin", b"main")
        self.git("checkout", "--detach")
        detached = self.commit_file("file.bin", b"detached")
        manifest = backup_lfs(self.project, self.snapshot)
        self.assertNotEqual(manifest["source_refs"]["HEAD"], manifest["source_refs"]["refs/heads/main"])
        self.assertEqual({entry["oid"] for entry in manifest["objects"]}, {main, detached})

    def test_normal_git_without_lfs_has_verified_empty_object_scope(self):
        (self.project / "plain.txt").write_text("ordinary Git content")
        self.git("add", "plain.txt")
        self.git("commit", "-m", "plain")
        manifest = backup_lfs(self.project, self.snapshot)
        self.assertTrue(manifest["verified"])
        self.assertEqual(manifest["objects"], [])
        self.assertEqual(manifest["source_refs"]["HEAD"], manifest["source_refs"]["refs/heads/main"])

    def test_external_cache_override_is_rejected(self):
        external = self.root / "outside-cache"
        external.mkdir()
        self.git("config", "lfs.storage", str(external))
        self.commit_file("file.bin", b"known pointer")
        with self.assertRaisesRegex(KnowledgeError, "lfs_storage_outside_git_directory"):
            backup_lfs(self.project, self.snapshot)
        self.assertFalse(self.snapshot.exists())


if __name__ == "__main__":
    unittest.main()
