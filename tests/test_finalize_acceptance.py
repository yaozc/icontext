import json
from pathlib import Path

from test_icontext import Fixture, document

from archive_cli import build_parser, execute
from finalize import finalize
from knowledge_writer import FINAL, OWNED_JSON, KnowledgeError, digest, fingerprint


class FinalizeAcceptanceTests(Fixture):
    def test_explicit_untracked_lfs_pointer_has_its_local_object_in_backup(self):
        self.init_git()
        target = self.directory / "backup"
        target.mkdir()
        content = b"Unique LFS working-tree object"
        oid = digest(content)
        source = self.project / "extra.bin"
        source.write_text(f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(content)}\n")
        object_path = Path("objects") / oid[:2] / oid[2:4] / oid
        local_cache = self.project / ".git/lfs" / object_path
        local_cache.parent.mkdir(parents=True)
        local_cache.write_bytes(content)
        finalize(self.project, "close", document(FINAL))
        result = finalize(self.project, "retire", backup_dir=target, include=["extra.bin"],
                          dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(result["status"], "READY_TO_RETIRE")
        self.assertEqual(result["backup"]["lfs_objects_verified"], 1)
        self.assertEqual((Path(result["backup"]["path"]) / "lfs" / object_path).read_bytes(), content)

    def test_new_source_requires_fresh_final_document_before_retirement(self):
        self.init_git()
        old = self.git("rev-parse", "HEAD").decode().strip()
        target = self.directory / "backup"
        target.mkdir()
        finalize(self.project, "close", document(FINAL, markdown=f"# Reviewed source\n\n{old}"))
        source = self.project / "source.txt"
        source.write_text("changed")
        self.git("add", "source.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "changed")
        new = self.git("rev-parse", "HEAD").decode().strip()

        retired = finalize(self.project, "retire", backup_dir=target,
                           dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(retired["source_version"]["head"], new)
        self.assertEqual(retired["final_document_source_version"]["head"], old)
        self.assertIn("final_document_source_changed", retired["missing"])
        self.assertEqual(retired["status"], "BACKUP_VERIFIED_REVIEW_REQUIRED")
        self.assertTrue(retired["backup"]["git_verified"])
        self.assertIn(old, (self.project / FINAL).read_text())

        finalize(self.project, "close", document(FINAL, markdown=f"# Reviewed source\n\n{new}",
                                                expected=fingerprint(self.project, FINAL)))
        ready = finalize(self.project, "retire", backup_dir=target,
                         dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(ready["status"], "READY_TO_RETIRE")
        self.assertEqual(ready["final_document_source_version"], ready["source_version"])

    def test_same_head_dirty_worktree_change_also_invalidates_final_document(self):
        self.init_git()
        target = self.directory / "backup"
        target.mkdir()
        finalize(self.project, "close", document(FINAL))
        (self.project / "source.txt").write_text("only working tree changed")
        retired = finalize(self.project, "retire", backup_dir=target,
                           dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(retired["status"], "BACKUP_VERIFIED_REVIEW_REQUIRED")
        self.assertIn("final_document_source_changed", retired["missing"])

    def test_unversioned_final_is_readable_but_cannot_authorize_retirement(self):
        self.init_git()
        target = self.directory / "backup"
        target.mkdir()
        note = self.project / FINAL
        note.parent.mkdir(parents=True)
        note.write_text("# Legacy report\n\nManually saved.\n")
        retired = finalize(self.project, "retire", backup_dir=target,
                           dependencies_reviewed=True, history_reviewed=True)
        self.assertIn("final_document_source_unverified", retired["missing"])
        self.assertEqual(retired["status"], "BACKUP_VERIFIED_REVIEW_REQUIRED")

    def test_failed_backup_never_leaves_the_previous_ready_status(self):
        self.init_git()
        target = self.directory / "backup"
        target.mkdir()
        finalize(self.project, "close", document(FINAL))
        first = finalize(self.project, "retire", backup_dir=target,
                         dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(first["status"], "READY_TO_RETIRE")
        path = self.project / "source.txt"
        path.write_text(f"version https://git-lfs.github.com/spec/v1\noid sha256:{'ab' * 32}\nsize 19\n")
        self.git("add", "source.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "LFS pointer")
        with self.assertRaisesRegex(KnowledgeError, "lfs_object_missing"):
            finalize(self.project, "retire", document(FINAL, markdown="# New report",
                                                     expected=fingerprint(self.project, FINAL)),
                     backup_dir=target, dependencies_reviewed=True, history_reviewed=True)
        manifest = json.loads((self.project / OWNED_JSON[1]).read_text())
        self.assertEqual(manifest["status"], "RETIRE_VERIFICATION_FAILED")
        self.assertIn("backup_or_recovery_verification_failed", manifest["missing"])
        self.assertTrue(Path(first["backup"]["path"]).is_dir())
        self.assertEqual(list(target.iterdir()), [Path(first["backup"]["path"])])

    def test_manual_final_document_edit_requires_review_on_every_attempt(self):
        self.init_git()
        target = self.directory / "backup"
        target.mkdir()
        finalize(self.project, "close", document(FINAL))
        with (self.project / FINAL).open("a") as stream:
            stream.write("\nAn unverified manual edit.\n")
        for _ in range(2):
            result = finalize(self.project, "retire", backup_dir=target,
                              dependencies_reviewed=True, history_reviewed=True)
            self.assertEqual(result["status"], "BACKUP_VERIFIED_REVIEW_REQUIRED")
            self.assertIn("final_document_not_reviewed", result["missing"])

    def test_submodule_content_change_invalidates_final_even_when_parent_fingerprint_matches(self):
        self.init_git()
        original = self.directory / "seed"
        original.mkdir()
        self.git("init", "-b", "main", cwd=original)
        (original / "child.txt").write_text("child source")
        self.git("add", "child.txt", cwd=original)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "commit", "-m", "child source", cwd=original)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", str(original), "child")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "add module")
        child = self.project / "child/child.txt"
        child.write_text("reviewed state A")
        closed = finalize(self.project, "close", document(FINAL))
        child.write_text("unreviewed state B")
        target = self.directory / "backup"
        target.mkdir()
        retired = finalize(self.project, "retire", backup_dir=target, include_submodules=True,
                           dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(retired["source_version"], closed["source_version"])
        self.assertIn("final_document_dependencies_changed_or_unverified", retired["missing"])
        self.assertEqual(retired["status"], "BACKUP_VERIFIED_REVIEW_REQUIRED")

    def test_icode_authorized_run_receipts_are_verified_and_failures_persist(self):
        self.init_git()
        state_dir = self.state
        data_root = self.directory / "icode"
        docs = data_root / "project_docs/project/main"
        docs.mkdir(parents=True)
        head = self.git("rev-parse", "HEAD").decode().strip()
        chapter = docs / "00_overview.md"
        chapters = ["00_overview.md", "90_glossary.md", "99_code_facts_audit.md"]
        for name in chapters:
            (docs / name).write_text(f"# Document chapter {name}\n")
        (docs / "_meta.json").write_text(json.dumps({
            "git_root": str(self.project), "branch": "main", "head_commit": head, "last_generated_commit": head,
            "chapter_sha256": {name: digest((docs / name).read_bytes()) for name in chapters},
        }))
        worklist = docs / "doc_worklist.json"
        worklist.write_text(json.dumps({"request_id": "fixture",
                                        "items": [{"target": name, "status": "done"} for name in chapters]}))
        snapshot = data_root / "bak_fixture"
        snapshot.mkdir()
        (snapshot / "MANIFEST.json").write_text(json.dumps({
            "command": "bak", "snapshot": snapshot.name, "source_path": str(self.project),
        }))
        relative_ticket = Path(".icode_output_1/01_plan.md")
        original = self.project / ".icode_output" / relative_ticket
        original.parent.mkdir(parents=True)
        original.write_text("Verified iCode ticket fixture")
        saved = snapshot / relative_ticket
        saved.parent.mkdir()
        saved.write_bytes(original.read_bytes())
        receipt = self.directory / "icode-result.json"
        receipt.write_text(json.dumps([
            {"operation": "doc", "status": "completed", "artifact_path": str(docs)},
            {"operation": "bak", "status": "completed", "artifact_path": str(snapshot)},
        ]))
        candidate = self.directory / "candidate.json"
        candidate.write_text(json.dumps(document(FINAL)))
        args = build_parser().parse_args([
            "--state-dir", str(state_dir), "finalize", "--mode", "close", "--project", str(self.project),
            "--candidate", str(candidate), "--icode-results", str(receipt),
        ])
        result = execute(args)
        self.assertEqual({item["operation"]: item["status"] for item in result["icode_results"]},
                         {"doc": "verified", "bak": "verified"})
        self.assertEqual(result["icode_results"][0]["chapters"][0]["path"], chapter.name)
        args.candidate = None
        worklist.write_text(json.dumps({"request_id": "missing-chapter", "items": [
            {"kind": "project_chapter", "target": name, "status": "done"}
            for name in [*chapters, "10_architecture.md"]
        ]}))
        incomplete_artifacts = execute(args)
        self.assertEqual(incomplete_artifacts["icode_results"][0]["status"], "unverified")
        self.assertIn("icode_doc_unverified", incomplete_artifacts["missing"])

        worklist.write_text(json.dumps({"request_id": "incomplete-fixture", "items": [
            {"target": name, "status": 'blocked' if name.startswith('99') else 'done'} for name in chapters
        ]}))
        unfinished = execute(args)
        self.assertEqual(unfinished["icode_results"][0]["status"], "unverified")
        self.assertIn("icode_doc_unverified", unfinished["missing"])

        receipt.write_text(json.dumps([
            {"operation": "doc", "status": "completed", "artifact_path": str(docs)},
            {"operation": "bak", "status": "failed", "reason": "Host returned an error"},
        ]))
        chapter.unlink()
        result = execute(args)
        self.assertEqual({item["operation"]: item["status"] for item in result["icode_results"]},
                         {"doc": "unverified", "bak": "failed"})
        self.assertIn("icode_doc_unverified", result["missing"])
        self.assertIn("icode_bak_failed", result["missing"])
        self.assertEqual(json.loads((self.project / result["manifest_path"]).read_text())["icode_results"],
                         result["icode_results"])
