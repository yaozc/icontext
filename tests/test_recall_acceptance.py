from test_icontext import Fixture, document
from knowledge_writer import INDEX, apply, recall, rebuild


class RecallAcceptanceTests(Fixture):
    def save_timeout(self, filename, value, *, scope="project"):
        path = ".ai/context/" + filename
        apply(self.project, [{
            **document(path, title="串口 timeout", markdown=f"# 串口 timeout\n\ntimeout={value}"),
            "scope": scope,
        }])
        return path

    def test_recall_marks_old_revision_and_surfaces_same_topic_disagreement(self):
        self.init_git()
        older_head = self.git("rev-parse", "HEAD").decode().strip()
        older = self.save_timeout("a-old.md", 40)
        (self.project / "source.txt").write_text("timeout=70")
        self.git("add", "source.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "change timeout")
        newer = self.save_timeout("z-current.md", 70)
        path = self.project / INDEX
        path.unlink()

        results = recall(self.project, "串口 timeout")
        self.assertEqual([result["path"] for result in results], [newer, older])
        self.assertEqual([result["applicability"] for result in results], ["review", "different_revision"])
        self.assertEqual(results[1]["source_version"]["head"], older_head)
        self.assertEqual(results[0]["conflicts_with"], [older])
        self.assertEqual(results[1]["conflicts_with"], [newer])
        selected = recall(self.project, "timeout=40", limit=1)
        self.assertEqual(selected[0]["conflicts_with"], [newer])
        self.assertFalse(path.exists())
        rebuild(self.project)
        self.assertIn(newer, path.read_text())

    def test_recall_reports_legacy_and_dirty_snapshot_as_distinct_evidence(self):
        self.init_git()
        saved = self.save_timeout("current.md", 40)
        legacy = self.project / ".codex/context/legacy.md"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("# legacy timeout\n\n版本无法确认。\n")
        (self.project / "source.txt").write_text("uncommitted timeout=70")

        results = {item["path"]: item for item in recall(self.project, "timeout")}
        self.assertEqual(results[saved]["applicability"], "different_worktree")
        self.assertEqual(results[legacy.relative_to(self.project).as_posix()]["applicability"], "unknown_version")

    def test_recall_deduplicates_migrated_bytes_and_keeps_distinct_topics(self):
        self.init_git()
        primary = self.save_timeout("a-active.md", 40)
        old = self.project / ".codex/context/a-active.md"
        old.parent.mkdir(parents=True)
        old.write_bytes((self.project / primary).read_bytes())
        unrelated = ".ai/context/other.md"
        apply(self.project, [{
            **document(unrelated, title="串口 timeout", markdown="另一个主题"),
            "tags": ["power"],
        }])

        found = {item["path"]: item for item in recall(self.project, "串口 timeout")}
        self.assertEqual(set(found), {primary, unrelated})
        self.assertEqual(found[primary]["conflicts_with"], [])
        index = (self.project / INDEX).read_text()
        self.assertIn(primary, index)
        self.assertNotIn(old.relative_to(self.project).as_posix(), index)

    def test_recall_does_not_treat_distinct_branch_scopes_as_conflicting(self):
        self.init_git()
        main = self.save_timeout("main.md", 40, scope="branch")
        self.git("checkout", "-b", "test-branch")
        feature = self.save_timeout("feature.md", 70, scope="branch")

        results = {item["path"]: item for item in recall(self.project, "串口 timeout")}
        self.assertEqual(results[main]["applicability"], "different_branch")
        self.assertEqual(results[feature]["applicability"], "review")
        self.assertEqual(results[feature]["conflicts_with"], [])
