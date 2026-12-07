import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[1]


class CompactionInstallTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="icontext-precompact-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.state = self.root / "state"
        self.project = self.root / "project"
        self.project.mkdir()
        self.env = {
            **os.environ, "CODEX_HOME": str(self.root / "codex"), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            Path(self.env[key]).mkdir()

    def invoke(self, argv, payload=None):
        run = subprocess.run(argv, env=self.env, cwd=self.project, input=payload, text=True,
                             capture_output=True, check=True)
        return json.loads(run.stdout) if run.stdout.strip() else None

    def install(self, *arguments):
        return self.invoke([str(REPO / "install.sh"), "--state-dir", str(self.state),
                            "--no-scheduler", *arguments])

    def archive_cli(self, *arguments):
        return self.invoke([sys.executable, "-B", str(REPO / "tools/archive_cli.py"), "--state-dir",
                            str(self.state), *arguments])

    def test_default_then_opt_in_is_idempotent_and_preserves_other_hooks(self):
        for agent, config in (
            ("codex-cli", self.root / "codex/hooks.json"),
            ("claude-cli", self.root / "claude/settings.json"),
        ):
            with self.subTest(agent=agent):
                user_group = {"matcher": "manual", "hooks": [{"type": "command", "command": "echo custom"}]}
                config.write_text(json.dumps({"hooks": {"PreCompact": [user_group]}, "custom": True}))
                report = self.install("--hooks", agent)
                self.assertEqual(report["hooks"][agent]["events"], ["SessionEnd"])
                self.assertEqual(json.loads(config.read_bytes())["hooks"]["PreCompact"], [user_group])

                self.install("--hooks", agent, "--with-compaction")
                first = config.read_bytes()
                part = json.loads(first)["hooks"]["PreCompact"]
                self.assertEqual(len(part), 2)
                self.assertEqual(part[0], user_group)
                report = self.install("--hooks", agent, "--with-compaction")
                self.assertFalse(report["hooks"][agent]["changed"])
                self.assertEqual(config.read_bytes(), first)

                self.install("--uninstall-hooks", agent)
                self.assertEqual(json.loads(config.read_bytes()), {"hooks": {"PreCompact": [user_group]}, "custom": True})

    def test_installed_hook_checks_project_opt_in_without_a_runner(self):
        self.install("--hooks", "all", "--with-compaction")
        for agent, config, transcript in (
            ("codex-cli", self.root / "codex/hooks.json", self.root / "codex/sessions/codex-1.jsonl"),
            ("claude-cli", self.root / "claude/settings.json", self.root / "claude/projects/fixture/claude-1.jsonl"),
        ):
            with self.subTest(agent=agent):
                command = json.loads(config.read_bytes())["hooks"]["PreCompact"][0]["hooks"][0]["command"]
                transcript.parent.mkdir(parents=True)
                transcript.write_text("{}\n")
                event = {"hook_event_name": "PreCompact", "trigger": "auto", "session_id": transcript.stem,
                         "transcript_path": str(transcript), "cwd": str(self.project)}
                self.archive_cli("configure", "--project", str(self.project), "--agent", agent,
                                 "--no-archive-on-compaction")
                self.invoke(shlex.split(command), json.dumps(event))
                jobs = self.archive_cli("status")
                self.assertNotIn(transcript.stem, [job["session_id"] for job in jobs])
                self.archive_cli("configure", "--project", str(self.project), "--archive-on-compaction")
                self.invoke(shlex.split(command), json.dumps(event))
                jobs = self.archive_cli("status")
                job = next(job for job in jobs if job["session_id"] == transcript.stem)
                self.assertEqual(job["trigger_reason"], "context_compaction")
                self.assertEqual(job["archive_status"], "pending")


if __name__ == "__main__":
    unittest.main()
