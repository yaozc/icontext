import json
from pathlib import Path
import os
import subprocess
import stat
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

from archive_policy import archive
from archive_cli import execute, build_parser, coverage_for
from archive_queue import Queue, authorized_project, config, project_stamp, update_config
from archive_worker import RunnerError, cleanup_check, drain, run_model, run_preferred
from finalize import finalize
from knowledge_writer import (
    Conflict, FINAL, INDEX, MAX_DOCUMENT, KnowledgeError, apply, digest, fingerprint, identity,
    migrate, recall, source_version,
)
from transcripts import historical


def document(path=".ai/context/notice.md", *, title="排查端口异常", markdown="# Notice\n\n最小验证。", expected=None):
    return {
        "path": path, "title": title, "markdown": markdown,
        "summary": "port timeout protocol", "tags": ["timeout"],
        "scope": "checkout" if "/handoff/" in path else "project",
        "source_agent": "test", "expected_sha256": expected,
    }


def candidate(*docs, state="completed", valuable=True):
    return {"tasks": [{"title": "test", "state": state, "valuable": valuable, "documents": list(docs), "reused": []}]}


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.project = self.directory / "project"
        self.project.mkdir()
        self.state = self.directory / "state"
        self.source = self.directory / "sessions"
        self.source.mkdir()

    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", "-C", str(cwd or self.project), *args], check=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return result.stdout

    def init_git(self):
        self.git("init", "-b", "main")
        (self.project / "source.txt").write_text("initial")
        self.git("add", "source.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-m", "base")

    def enable_source(self, agent="codex-cli"):
        def change(settings):
            settings["projects"][str(self.project)] = {
                "agents": [agent], "allow_model": True, "checkout": project_stamp(self.project),
                "runner_destination": agent,
            }
            settings["transcript_roots"] = {agent: [str(self.source), str(self.directory / "archived")]}
        update_config(self.state, change)

    def transcript(self, session="session-1"):
        file = self.source / (session + ".jsonl")
        file.write_text(json.dumps({
            "type": "session_meta", "payload": {"id": session, "cwd": str(self.project), "model_provider": "openai"},
        }) + "\n")
        self.append(file, "only needed source")
        return file

    def append(self, file, body):
        record = {"type": "response_item", "payload": {"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": body}]}}
        with file.open("a") as stream:
            stream.write(json.dumps(record) + "\n")


class WriteTests(Fixture):
    def test_original_paths_legacy_search_index_and_project_identity(self):
        old = self.project / ".codex/context/legacy.md"
        old.parent.mkdir(parents=True)
        old.write_text("# 临时排查\n\n旧证据。\n")
        self.assertEqual(migrate(self.project)[0]["status"], "ready")
        self.assertFalse((self.project / ".ai").exists())
        self.assertEqual(recall(self.project, "临时排查")[0]["path"], ".codex/context/legacy.md")
        self.assertEqual(migrate(self.project, dry_run=False)[0]["status"], "copied")
        self.assertEqual(migrate(self.project, dry_run=False)[0]["status"], "exists")
        result = apply(self.project, [document()])
        note = (self.project / result[0]["path"]).read_text()
        self.assertIn(identity(self.project)["project_id"], note)
        self.assertIn("端口", (self.project / INDEX).read_text())
        self.assertEqual(recall(self.project, "port timeout")[0]["path"], result[0]["path"])
        self.assertTrue(old.is_file())

    def test_writer_blocks_traversal_symlink_and_conflicting_updates(self):
        with self.assertRaises(KnowledgeError):
            apply(self.project, [document(".ai/context/../outside.md")])
        path = ".ai/context/notice.md"
        original = apply(self.project, [document(path)])[0]["sha256"]
        variants = [document(path, markdown="独立内容" + str(index), expected=original) for index in range(2)]

        def attempt(item):
            try:
                return apply(self.project, [item])[0]["changed"]
            except Conflict:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(attempt, variants)), [False, True])
        self.assertNotEqual(original, fingerprint(self.project, path))
        victim = self.directory / "victim.md"
        victim.write_text("keep")
        (self.project / ".ai/context/linked.md").symlink_to(victim)
        with self.assertRaises(OSError):
            apply(self.project, [document(".ai/context/linked.md")])
        self.assertEqual(victim.read_text(), "keep")

    def test_write_redacts_secret_and_skip_when_same_content(self):
        token = "sk-" + "a" * 24
        item = document(markdown=f"api_key: {token}")
        first = apply(self.project, [item])[0]
        second = apply(self.project, [item])[0]
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        self.assertNotIn(token, (self.project / first["path"]).read_text())

    def test_archive_task_decisions_stay_independent(self):
        tasks = candidate(document())["tasks"]
        tasks += candidate(document(".ai/handoff/next.md"), state="incomplete")["tasks"]
        tasks += candidate(valuable=False, state="uncertain")["tasks"]
        result = archive(self.project, {"tasks": tasks})
        self.assertEqual(result["task_state"], "incomplete")
        self.assertEqual([len(task["outputs"]) for task in result["tasks"]], [1, 1, 0])
        with self.assertRaises(KnowledgeError):
            archive(self.project, candidate(document(), state="incomplete"))

    def test_worktrees_share_logical_identity_but_not_notes(self):
        self.init_git()
        linked = self.directory / "linked"
        self.git("worktree", "add", "-b", "subset", str(linked))
        apply(linked, [document(".ai/handoff/next.md")])
        apply(self.project, [document()])
        self.assertEqual(identity(linked)["project_id"], identity(self.project)["project_id"])
        self.assertNotEqual(identity(linked)["checkout_id"], identity(self.project)["checkout_id"])
        self.assertFalse((self.project / ".ai/handoff/next.md").exists())


class WorkerTests(Fixture):
    def test_offline_lifecycle_duplicate_move_incremental_and_cleanup(self):
        self.enable_source()
        source = self.transcript()
        queue = Queue(self.state)
        event = {"session_id": "session-1", "transcript_path": str(source), "cwd": str(self.project),
                 "hook_event_name": "SessionEnd", "reason": "other"}
        command = [sys.executable, str(REPO / "hooks/on_session_event.py"), "--agent", "codex-cli",
                   "--state-dir", str(self.state)]
        subprocess.run(command, input=json.dumps({**event, "hook_event_name": "Stop"}), text=True, check=True)
        self.assertFalse(queue.list())
        subprocess.run(command, input=json.dumps(event), text=True, check=True,
                       env={**os.environ, "ICONTEXT_INTERNAL_RUNNER": "1"})
        self.assertFalse(queue.list())
        subprocess.run(command, input=json.dumps(event), text=True, check=True)
        first = queue.list()[0]
        self.assertEqual(first["trigger_reason"], "unknown")
        job_id = queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        self.assertEqual(job_id, first["job_id"])

        calls = []

        def runner(agent, prompt):
            calls.append(prompt)
            return candidate(document() if len(calls) == 1 else document(".ai/context/next.md"))
        result = drain(self.state, queue, runner=runner)
        self.assertEqual(result["processed"][0]["status"], "completed")
        self.assertEqual(queue.list()[0]["processed_checkpoint"], source.stat().st_size)
        self.assertEqual(cleanup_check(queue, config(self.state), queue.list()[0])["eligibility"], "unknown")
        self.assertEqual(cleanup_check(queue, config(self.state), queue.list()[0], True)["eligibility"], "eligible")
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        self.assertEqual(drain(self.state, queue, runner=runner)["processed"][0]["status"], "skipped")
        self.assertEqual(len(calls), 1)

        archived = self.directory / "archived" / source.name
        archived.parent.mkdir()
        source.rename(archived)
        self.append(archived, "new source text with api_key: sk-" + "c" * 24)
        self.assertEqual(cleanup_check(queue, config(self.state), queue.list()[0], True)["eligibility"], "blocked")
        self.assertEqual(coverage_for(self.state, self.project, verify=True)["outstanding_jobs"], 1)
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        self.assertEqual(drain(self.state, queue, runner=runner)["processed"][0]["status"], "completed")
        self.assertNotIn("only needed source", calls[-1])
        self.assertIn("new source text", calls[-1])
        self.assertNotIn("sk-" + "c" * 24, calls[-1])
        self.assertEqual(len(queue.list()[0]["output_refs"]), 2)

    def test_queue_recovers_and_does_not_drop_arrival_during_processing(self):
        self.enable_source()
        source = self.transcript()
        queue = Queue(self.state)
        job_id = queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        claimed = queue.claim()
        self.assertEqual(queue.recover(), 1)
        claimed = queue.claim()
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        queue.finish(claimed, "completed")
        self.assertEqual(queue.list(job_id)[0]["archive_status"], "pending")

    def test_duplicate_event_keeps_rate_limit_delay_and_progress_resets_attempts(self):
        self.enable_source()
        source = self.transcript()
        queue = Queue(self.state)
        job_id = queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        queue.finish(queue.claim(), "pending", error="runner_rate_limited", retry_after=60)
        before = queue.list(job_id)[0]["next_attempt_at"]
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        self.assertEqual(queue.list(job_id)[0]["next_attempt_at"], before)
        self.assertIsNone(queue.claim())
        with queue.connect() as connection:
            connection.execute("UPDATE jobs SET next_attempt_at=0 WHERE job_id=?", (job_id,))
        claimed = queue.claim()
        self.assertEqual(claimed["attempt_count"], 2)
        queue.finish(claimed, "pending", checkpoint=source.stat().st_size, fingerprint=digest(source.read_bytes()))
        self.assertEqual(queue.list(job_id)[0]["attempt_count"], 0)

    def test_transcript_mismatch_and_opt_out_refuse_model(self):
        self.enable_source()
        source = self.transcript("real-id")
        queue = Queue(self.state)
        queue.enqueue("codex-cli", "wrong-id", self.project, source, "SessionEnd", "unknown", delay=0)
        def never_called(agent, prompt):
            self.fail("未授权或身份不匹配时不得调用模型")
        drain(self.state, queue, runner=never_called)
        self.assertEqual(queue.list()[0]["last_error"], "source_session_or_project_mismatch")
        queue.enqueue("codex-cli", "real-id", self.project, source, "SessionEnd", "unknown", delay=0)
        drain(self.state, queue, runner=run_model)
        self.assertIn(queue.list()[0]["last_error"], ("runner_isolation_probe_required", "runner_not_installed"))

    def test_history_preserves_sources_and_reports_scan_boundary(self):
        self.enable_source()
        source = self.transcript()
        before = digest(source.read_bytes())
        found, counts = historical(config(self.state), "codex-cli", self.project, session_id="session-1")
        self.assertEqual(found, [("session-1", source)])
        self.assertEqual(counts["scanned_files"], 1)
        self.assertFalse((self.state / "archive_queue.sqlite").exists())
        self.assertEqual(before, digest(source.read_bytes()))

    def test_history_cursor_and_manual_coverage(self):
        self.enable_source()
        source = self.transcript("session-1")
        self.transcript("session-2")
        settings = config(self.state)
        batch, coverage = historical(settings, "codex-cli", self.project, limit=1)
        self.assertEqual([item[0] for item in batch], ["session-1"])
        second, _ = historical(settings, "codex-cli", self.project, limit=1,
                               after=coverage["next_cursor"])
        self.assertEqual([item[0] for item in second], ["session-2"])
        proposal = self.directory / "candidate.json"
        proposal.write_text(json.dumps(candidate(document())))
        args = build_parser().parse_args([
            "--state-dir", str(self.state), "archive", "--project", str(self.project), str(proposal),
            "--agent", "codex-cli", "--session-id", "session-1", "--transcript", str(source),
            "--covered-sha256", digest(source.read_bytes()),
        ])
        self.assertTrue(execute(args)["coverage_recorded"])
        queue = Queue(self.state, create=False)
        self.assertEqual(queue.list()[0]["trigger_reason"], "manual_archive")
        self.assertEqual(queue.list()[0]["processed_checkpoint"], source.stat().st_size)

    def test_crash_after_write_reuses_staged_candidate(self):
        self.enable_source()
        source = self.transcript()
        queue = Queue(self.state)
        job_id = queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        self.assertEqual(queue.claim()["job_id"], job_id)
        data = candidate(document())
        version = {"branch": None, "head": None, "dirty": None, "working_tree_fingerprint": None}
        queue.stage_candidate(job_id, digest(source.read_bytes()), data)
        archive(self.project, data, source="codex-cli", observed_version=version)

        def never_called(agent, prompt):
            self.fail("进程重启应继续已校验的候选")

        result = drain(self.state, queue, runner=never_called)
        self.assertEqual(result["processed"][0]["status"], "skipped")
        self.assertEqual(len(queue.list()[0]["output_refs"]), 1)

    def test_provider_fallback_requires_named_opt_in_and_stays_after_rate_limit(self):
        calls = []

        def runner(agent, prompt):
            calls.append(agent)
            if agent == "codex-cli":
                raise RunnerError("runner_rate_limited", retryable=True)
            return candidate(valuable=False)

        job = {"agent": "codex-cli", "attempt_count": 1}
        configured = {"runner_destination": "codex-cli"}
        with self.assertRaises(RunnerError):
            run_preferred({}, {**configured, "fallback_runners": ["claude-cli"]}, job, "", runner)
        self.assertEqual(calls, ["codex-cli"])
        job["attempt_count"] = 4
        with self.assertRaises(RunnerError):
            run_preferred({}, configured, job, "", runner)
        self.assertEqual(calls, ["codex-cli", "codex-cli"])
        _, used = run_preferred({}, {**configured, "fallback_runners": ["claude-cli"]}, job, "", runner)
        self.assertEqual(used, "claude-cli")
        self.assertEqual(calls[-2:], ["codex-cli", "claude-cli"])
        with self.assertRaisesRegex(RunnerError, "runner_destination_not_authorized"):
            run_preferred({}, {}, job, "", runner)
        self.assertEqual(len(calls), 4)

    def test_project_replacement_and_nested_denial(self):
        self.enable_source()
        nested = self.project / "different"
        nested.mkdir()
        update_config(self.state, lambda settings: settings["projects"].__setitem__(
            str(nested), {"agents": ["claude-cli"], "checkout": project_stamp(nested)}
        ))
        self.assertIsNone(authorized_project(config(self.state), str(nested), "codex-cli"))
        source = self.transcript()
        queue = Queue(self.state)
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        self.project.rename(self.directory / "older_project")
        self.project.mkdir()
        self.enable_source()

        def never_called(agent, prompt):
            self.fail("不能将旧 checkout 的会话绑定给替换目录")

        drain(self.state, queue, runner=never_called)
        self.assertEqual(queue.list()[0]["last_error"], "checkout_identity_mismatch")

    def test_runner_return_cannot_write_to_new_directory(self):
        self.enable_source()
        source = self.transcript()
        queue = Queue(self.state)
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)

        def replace_project(agent, prompt):
            self.project.rename(self.directory / "original")
            self.project.mkdir()
            return candidate(document())

        result = drain(self.state, queue, runner=replace_project)
        self.assertEqual(result["processed"][0]["status"], "failed")
        self.assertEqual(queue.list()[0]["last_error"], "checkout_identity_mismatch")
        self.assertFalse((self.project / ".ai").exists())

    def test_turn_cwd_mismatch_never_sends_later_messages(self):
        self.enable_source()
        source = self.transcript()
        with source.open("a") as file:
            file.write(json.dumps({"type": "turn_context", "payload": {"cwd": str(self.directory / "private")}}) + "\n")
        self.append(source, "must not send")
        queue = Queue(self.state)
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)

        def never_called(agent, prompt):
            self.fail("外部工程消息禁止交给模型")

        result = drain(self.state, queue, runner=never_called)
        self.assertEqual(result["processed"][0]["status"], "failed")
        self.assertEqual(queue.list()[0]["last_error"], "source_session_or_project_mismatch")

    def test_compaction_marks_partial_coverage(self):
        self.enable_source()
        source = self.transcript()
        queue = Queue(self.state)
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        drain(self.state, queue, runner=lambda agent, prompt: candidate(document()))
        with source.open("a") as file:
            file.write(json.dumps({"type": "compacted", "payload": {"message": "summary only"}}) + "\n")
        queue.enqueue("codex-cli", "session-1", self.project, source, "SessionEnd", "unknown", delay=0)
        result = drain(self.state, queue, runner=lambda agent, prompt: candidate(valuable=False))
        self.assertEqual(result["processed"][0]["status"], "partial")
        self.assertEqual(queue.list()[0]["last_error"], "uncovered_source_blocks")

    def test_claude_session_end_contract_with_offline_fixture(self):
        self.enable_source("claude-cli")
        source = self.source / "claude-fixture.jsonl"
        source.write_text(json.dumps({
            "type": "user", "sessionId": "claude-fixture", "cwd": str(self.project),
            "message": {"role": "user", "content": [{"type": "text", "text": "串口重连还需验证"}]},
        }) + "\n")
        event = {"session_id": "claude-fixture", "transcript_path": str(source), "cwd": str(self.project),
                 "hook_event_name": "SessionEnd", "reason": "prompt_input_exit"}
        subprocess.run([sys.executable, str(REPO / "hooks/on_session_event.py"), "--agent", "claude-cli",
                        "--state-dir", str(self.state)], input=json.dumps(event), text=True, check=True)
        queue = Queue(self.state)
        queue.enqueue("claude-cli", "claude-fixture", self.project, source, "SessionEnd", "session_end", delay=0)

        def runner(agent, prompt):
            self.assertEqual(agent, "claude-cli")
            self.assertIn("串口重连还需验证", prompt)
            return candidate(document(".ai/handoff/claude-next.md"), state="incomplete")

        self.assertEqual(drain(self.state, queue, runner=runner)["processed"][0]["status"], "completed")
        self.assertEqual(queue.list()[0]["trigger_reason"], "session_end")
        self.assertTrue((self.project / ".ai/handoff/claude-next.md").is_file())


class FinalizeTests(Fixture):
    def test_source_fingerprint_distinguishes_staging_from_same_worktree(self):
        self.init_git()
        path = self.project / "source.txt"
        path.write_text("stage A")
        self.git("add", "source.txt")
        path.write_text("same working file")
        old = source_version(self.project)
        path.write_text("stage B")
        self.git("add", "source.txt")
        path.write_text("same working file")
        self.assertNotEqual(old["working_tree_fingerprint"], source_version(self.project)["working_tree_fingerprint"])

    def test_retire_covers_unparseable_knowledge_and_reports_icode_gap(self):
        self.init_git()
        large_note = self.project / ".ai/context/large.md"
        large_note.parent.mkdir(parents=True)
        large_note.write_bytes(b"x" * (MAX_DOCUMENT + 1))
        ticket = self.project / ".icode_output/.icode_output_1/01_plan.md"
        ticket.parent.mkdir(parents=True)
        ticket.write_text("unique archived material")
        target = self.directory / "backup"
        target.mkdir()
        finalize(self.project, "close", document(FINAL))
        result = finalize(self.project, "retire", backup_dir=target, dependencies_reviewed=True,
                          history_reviewed=True)
        self.assertIn("icode_artifacts_need_explicit_backup", result["missing"])
        self.assertEqual((Path(result["backup"]["path"]) / "workspace/.ai/context/large.md").stat().st_size,
                         MAX_DOCUMENT + 1)
        snapshot = self.directory / "bak_fixture"
        saved = snapshot / ".icode_output_1/01_plan.md"
        saved.parent.mkdir(parents=True)
        saved.write_bytes(ticket.read_bytes())
        saved.chmod(stat.S_IMODE(ticket.stat().st_mode))
        (snapshot / "MANIFEST.json").write_text(json.dumps({
            "command": "bak", "snapshot": snapshot.name, "source_path": str(self.project),
        }))
        referred = finalize(self.project, "retire", backup_dir=target, icode_backup=snapshot,
                            dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(referred["status"], "READY_TO_RETIRE")
        self.assertEqual(referred["icode_backup"]["matched_files"], 1)
        included = finalize(self.project, "retire", backup_dir=target, include=[".icode_output"],
                            dependencies_reviewed=True, history_reviewed=True)
        self.assertEqual(included["status"], "READY_TO_RETIRE")
        self.assertTrue((Path(included["backup"]["path"]) / "workspace/.icode_output/.icode_output_1/01_plan.md").is_file())

    def test_pause_and_close_record_without_global_state(self):
        self.init_git()
        result = finalize(self.project, "pause", document(".ai/handoff/project-pause.md"))
        self.assertEqual(result["mode"], "pause")
        self.assertFalse((self.project / FINAL).exists())
        result = finalize(self.project, "close", document(FINAL))
        self.assertEqual(result["status"], "CLOSED_LOCAL")
        self.assertEqual(result["session_coverage"]["status"], "not_scanned")
        self.assertFalse(self.state.exists())

    def test_retire_verifies_distinct_staged_working_tree_and_local_refs(self):
        self.init_git()
        self.git("branch", "local-only")
        source = self.project / "source.txt"
        source.write_text("staged")
        self.git("add", "source.txt")
        source.write_text("working")
        untracked = self.project / "input.txt"
        untracked.write_text("extra")
        target = self.directory / "backup"
        target.mkdir()
        finalize(self.project, "close", document(FINAL))
        result = finalize(self.project, "retire", backup_dir=target, include=["input.txt"])
        self.assertEqual(result["status"], "BACKUP_VERIFIED_REVIEW_REQUIRED")
        path = Path(result["backup"]["path"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)
        manifest = json.loads((path / "manifest.json").read_text())
        self.assertTrue(manifest["git"]["staged_state_verified"])
        self.assertIn("refs/heads/local-only", manifest["git"]["refs"])
        self.assertEqual((path / "workspace/source.txt").read_text(), "working")
        self.assertEqual((path / "workspace/input.txt").read_text(), "extra")
        self.assertEqual(source.read_text(), "working")
        with self.assertRaises(KnowledgeError):
            finalize(self.project, "retire", backup_dir=self.project)


if __name__ == "__main__":
    unittest.main()
