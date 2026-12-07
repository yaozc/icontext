import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "tools"))

from icode_readonly import discover
from knowledge_writer import digest


class ICodeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.project = root / "project"
        self.project.mkdir()
        self.data = root / "data"
        self.data.mkdir()
        self.skill = root / "skill"
        tools = self.skill / "tools"
        tools.mkdir(parents=True)
        (tools / "icode_control.py").write_text(
            "import json\n"
            "def read_metadata_readonly(ticket):\n"
            "    if (ticket / 'pending').exists():\n"
            "        raise ValueError('transaction pending')\n"
            "    raw = json.loads((ticket / '.ico_metadata.json').read_text())\n"
            "    if raw.get('storage_version') == 2:\n"
            "        return json.loads((ticket / '.ico_storage' / 'pointer.json').read_text())\n"
            "    return raw\n"
        )

    def make_ticket(self, number, *, root=None):
        path = (root or self.project / ".icode_output") / f".icode_output_{number}"
        path.mkdir(parents=True)
        value = {"ticket_id": f"t-{number}", "requirement": "receiver timeout",
                 "delivery_verdict": "verification_pending", "status": "completed",
                 "verification_runs": [{"phase": "test", "status": "pass"}]}
        (path / ".ico_metadata.json").write_text(json.dumps(value))
        (path / "01_plan.md").write_text("# Timeout\n\nVerify the receiver timeout.")
        return path, value

    def test_compatible_icode_reader_and_pending_do_not_write(self):
        inline, _ = self.make_ticket(1)
        storage, logical = self.make_ticket(2)
        (storage / ".ico_storage").mkdir()
        (storage / ".ico_storage/pointer.json").write_text(json.dumps(logical))
        (storage / ".ico_metadata.json").write_text('{"storage_version":2}')
        pending, _ = self.make_ticket(3)
        (pending / "pending").touch()
        before = {str(path): digest(path.read_bytes()) for path in self.project.rglob("*.json")}
        result = discover(self.project, skill_root=self.skill, data_root=self.data, topic="receiver")
        self.assertEqual({item["ticket_id"] for item in result["evidence"]}, {"t-1", "t-2"})
        self.assertEqual(result["diagnostics"], [{"code": "icode_coverage_unconfirmed", "path": str(pending)}])
        self.assertIn(str(inline / "01_plan.md"), result["evidence"][0]["artifacts"])
        self.assertEqual(result["evidence"][0]["delivery_verdict"], "verification_pending")
        self.assertEqual(before, {str(path): digest(path.read_bytes()) for path in self.project.rglob("*.json")})
        self.assertFalse(list(self.skill.rglob("__pycache__")))

    def test_history_binds_project_and_validates_logical_ticket_identity(self):
        valid, _ = self.make_ticket(9, root=self.data / "archives")
        mismatched, _ = self.make_ticket(10, root=self.data / "archives")
        foreign, _ = self.make_ticket(11, root=self.data / "archives")
        (self.data / "index.json").write_text(json.dumps({"tickets": [
            {"ticket_id": "t-9", "project_path": str(self.project), "archive_path": str(valid)},
            {"ticket_id": "wrong", "project_path": str(self.project), "archive_path": str(mismatched)},
            {"ticket_id": "t-11", "project_path": str(self.project / "foreign"), "backup_path": str(foreign)},
        ]}))
        result = discover(self.project, skill_root=self.skill, data_root=self.data)
        self.assertEqual([item["ticket_id"] for item in result["evidence"]], ["t-9"])
        self.assertEqual(result["diagnostics"][0]["path"], str(mismatched))

    def test_no_reader_reports_unconfirmed_and_no_icode_has_no_side_effects(self):
        empty = discover(self.project, skill_root=self.skill / "absent", data_root=self.data)
        self.assertEqual(empty, {"evidence": [], "diagnostics": []})
        self.make_ticket(1)
        result = discover(self.project, skill_root=self.skill / "absent", data_root=self.data)
        self.assertEqual(result["evidence"], [])
        self.assertEqual(result["diagnostics"], [{"code": "icode_reader_missing"}])

    def test_cli_retrieves_the_scoped_project_knowledge(self):
        directory = self.data / "project_docs" / "project" / "main"
        directory.mkdir(parents=True)
        (directory / "_meta.json").write_text(json.dumps({"git_root": str(self.project), "branch": "main"}))
        note = directory / "00_overview.md"
        note.write_text("# Receiver contract\n\nProtocol handles timeout.")
        result = subprocess.run(
            [sys.executable, "-B", str(REPOSITORY / "tools/archive_cli.py"), "icode", "--project", str(self.project),
             "--data-root", str(self.data), "--skill-root", str(self.skill), "receiver"],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, check=True, capture_output=True, text=True,
        )
        self.assertEqual(json.loads(result.stdout)["evidence"][0]["path"], str(note))

    def test_control_links_and_foreign_project_identity_never_expose_ticket(self):
        path, value = self.make_ticket(1)
        external = self.project.parent / "foreign"
        external.mkdir()
        linked_metadata = external / "private.json"
        linked_metadata.write_text(json.dumps({**value, "project_path": str(external), "requirement": "outside marker"}))
        (path / ".ico_metadata.json").unlink()
        (path / ".ico_metadata.json").symlink_to(linked_metadata)
        other, other_meta = self.make_ticket(2)
        (other / ".ico_metadata.json").write_text(json.dumps({**other_meta, "project_path": str(external)}))
        archive, _ = self.make_ticket(3, root=self.data / "archive")
        (self.data / "index.json").write_text(json.dumps({"tickets": [
            {"project_path": str(self.project), "archive_path": str(archive)},
        ]}))
        result = discover(self.project, skill_root=self.skill, data_root=self.data)
        self.assertFalse(result["evidence"])
        self.assertEqual(len(result["diagnostics"]), 2)

    def test_detached_head_only_returns_the_matching_source_version(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.project), *args],
                                           text=True, stderr=subprocess.DEVNULL).strip()

        git("init", "-b", "main")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "commit", "--allow-empty", "-m", "initial")
        head = git("rev-parse", "HEAD")
        git("checkout", "--detach")
        for name, commit in (("main", head), ("release", "a" * 40)):
            directory = self.data / "project_docs/project" / name
            directory.mkdir(parents=True)
            (directory / "_meta.json").write_text(json.dumps({
                "git_root": str(self.project), "branch": name, "head_commit": commit,
            }))
            (directory / "00_overview.md").write_text("# Source facts")
        results = discover(self.project, skill_root=self.skill, data_root=self.data)["evidence"]
        self.assertEqual([(item["branch"], item["source_version"]) for item in results], [("main", head)])


if __name__ == "__main__":
    unittest.main()
