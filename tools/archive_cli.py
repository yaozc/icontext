#!/usr/bin/env python3
"""管理 iContext 归档、迁移、补录和结项。"""

import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

sys.dont_write_bytecode = True

from archive_policy import archive
from archive_queue import AGENTS, Queue, authorized_project, config, project_stamp, state_root, update_config
from archive_worker import SUPPORTED_RUNNERS, cleanup_check, coverage_error, drain, probe_runner
from finalize import finalize
from knowledge_writer import KnowledgeError, canonical_root, identity, load_candidate, migrate, redact
from transcripts import historical, read as read_transcript


def parse_day(value):
    return datetime.combine(date.fromisoformat(value), datetime.min.time(), tzinfo=timezone.utc).timestamp()


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", help="默认使用 ICONTEXT_STATE_DIR 或标准用户状态目录")
    commands = parser.add_subparsers(dest="command", required=True)

    manual = commands.add_parser("archive", help="使用当前 Agent 生成的任务候选")
    manual.add_argument("--project", default=".")
    manual.add_argument("candidate", help="候选 JSON，- 从标准输入读取")
    manual.add_argument("--agent", choices=("codex-cli", "claude-cli"))
    manual.add_argument("--session-id")
    manual.add_argument("--transcript")
    manual.add_argument("--covered-sha256", help="可选，明确确认覆盖的实际 Transcript SHA256")

    legacy = commands.add_parser("migrate", help="将旧版 .codex 知识按需复制到 .ai")
    legacy.add_argument("--project", default=".")
    migrate_mode = legacy.add_mutually_exclusive_group()
    migrate_mode.add_argument("--dry-run", action="store_true", help="默认，只报告")
    migrate_mode.add_argument("--apply", action="store_true")

    final = commands.add_parser("finalize", help="暂停、基础结项或备份恢复")
    final.add_argument("--project", default=".")
    final.add_argument("--mode", choices=("pause", "close", "retire"), required=True)
    final.add_argument("--candidate", help="结项或交接 JSON 对象")
    final.add_argument("--backup-dir", help="已存在且经授权的工程外备份目录")
    final.add_argument("--icode-backup", type=Path, help="已生成的 iCode bak 快照目录，结项时只读核验")
    final.add_argument("--icode-results", help="登记经用户授权执行的 iCode doc/bak 结果并回读现有产物")
    final.add_argument("--include", action="append", default=[], help="补充备份的工程相对文件路径")
    final.add_argument("--include-submodules", action="store_true", help="递归备份并验证已初始化的 Git 子模块")
    final.add_argument("--dependencies-reviewed", action="store_true", help="已审查外部依赖及环境的恢复范围")
    final.add_argument("--history-reviewed", action="store_true", help="已审查工程所需会话、附件和历史资料的覆盖范围")

    icode = commands.add_parser("icode", help="查询 iCode 知识和工单候选")
    icode.add_argument("--project", default=".")
    icode.add_argument("--skill-root", type=Path, help="明确可信的 iCode 安装目录")
    icode.add_argument("--data-root", type=Path, help="已获授权的 iCode 数据目录")
    icode.add_argument("topic", nargs="?", default="")

    setup = commands.add_parser("configure", help="登记允许处理的工程与宿主")
    setup.add_argument("--project", default=".")
    setup.add_argument("--agent", choices=AGENTS, action="append")
    compaction = setup.add_mutually_exclusive_group()
    compaction.add_argument("--archive-on-compaction", action="store_true", default=None)
    compaction.add_argument("--no-archive-on-compaction", dest="archive_on_compaction", action="store_false")
    setup.add_argument("--icode-skill-root", type=Path, help="允许自动归档时使用的可信 iCode 安装目录")
    setup.add_argument("--icode-data-root", type=Path, help="允许自动归档读取的 iCode 数据目录")
    setup.add_argument("--clear-icode", action="store_true")
    model = setup.add_mutually_exclusive_group()
    model.add_argument("--allow-model", dest="allow_model", action="store_true", default=None,
                       help="允许使用本工程明确选定的归档模型目的地")
    model.add_argument("--deny-model", dest="allow_model", action="store_false")
    destination = setup.add_mutually_exclusive_group()
    destination.add_argument("--runner-destination", choices=SUPPORTED_RUNNERS,
                             help="授权这个来源宿主使用其官方模型端点")
    destination.add_argument("--clear-runner-destination", action="store_true")
    fallback = setup.add_mutually_exclusive_group()
    fallback.add_argument("--fallback-runner", choices=SUPPORTED_RUNNERS, action="append",
                          help="明确授权将最小归档输入交给这个备选宿主")
    fallback.add_argument("--clear-fallback", action="store_true")
    setup.add_argument("--remove", action="store_true", help="撤销工程授权并保留既有队列记录")

    probe = commands.add_parser("probe-runner", help="用合成数据检验来源宿主的隔离和 JSON 输出")
    probe.add_argument("agent", choices=SUPPORTED_RUNNERS)

    consume = commands.add_parser("drain", help="消费到期任务后退出")
    consume.add_argument("--limit", type=int, default=10)

    status = commands.add_parser("status", help="查询队列状态")
    status.add_argument("--job")
    status.add_argument("--project")
    status.add_argument("--limit", type=int, default=100)

    retry = commands.add_parser("retry", help="重试失败或部分归档")
    retry.add_argument("job")

    scan = commands.add_parser("import-history", help="按筛选条件扫描离线记录，默认仅预览")
    scan.add_argument("--agent", choices=AGENTS, required=True)
    scan.add_argument("--project", default=".")
    scan.add_argument("--from", dest="start", type=parse_day, help="文件修改时间起点 UTC，YYYY-MM-DD")
    scan.add_argument("--before", type=parse_day, help="文件修改时间上界 UTC，YYYY-MM-DD")
    scan.add_argument("--session-id")
    scan.add_argument("--limit", type=int, default=20)
    scan.add_argument("--after", help="继续处理上一批返回的 next_cursor 之后的文件")
    scan.add_argument("--enqueue", action="store_true")
    scan.add_argument("--dry-run", action="store_true")

    cleanup = commands.add_parser("cleanup-check", help="核验清理候选，保留会话文件")
    cleanup.add_argument("job")
    cleanup.add_argument("--reviewed", action="store_true",
                         help="已人工核对会话要点、附件及必要资料的保存范围")
    return parser


def coverage_for(root, project, *, verify=False):
    try:
        jobs = Queue(root, create=False).list(project=project, limit=10001)
    except FileNotFoundError:
        return None
    if not jobs:
        return None
    settings = config(root) if verify else None
    recorded, outstanding = [], []
    for job in jobs:
        unfinished = (job["archive_status"] not in ("completed", "skipped")
                      or job["last_error"] or not job["content_fingerprint"])
        if unfinished or (settings is not None and coverage_error(settings, job)):
            outstanding.append(job["job_id"])
        else:
            recorded.append(job["session_id"])
    return {
        "status": "queue_verified" if verify else "queue_snapshot",
        "session_ids": list(dict.fromkeys(recorded))[:200],
        "sources": sorted({job["agent"] for job in jobs}),
        "recorded_jobs": len(recorded), "verified_jobs": len(recorded) if verify else None,
        "outstanding_jobs": len(outstanding),
        "outstanding_refs": outstanding[:200], "inventory_truncated": len(jobs) > 10000,
        "history_outside_queue": "not_scanned",
    }


def execute(args):
    root = state_root(args.state_dir)
    command = args.command
    if hasattr(args, "limit") and not 1 <= args.limit <= 1000:
        raise KnowledgeError("limit 须为 1 至 1000")
    if command == "archive":
        project = canonical_root(args.project)
        metadata = (args.agent, args.session_id, args.transcript, args.covered_sha256)
        verified = None
        if any(metadata):
            if not all(metadata):
                raise KnowledgeError("登记会话覆盖需要 agent、session-id、transcript 和 covered-sha256")
            settings = config(root)
            if authorized_project(settings, str(project), args.agent) != project:
                raise KnowledgeError("工程没有该宿主的会话覆盖登记授权")
            verified = read_transcript(settings, {
                "agent": args.agent, "session_id": args.session_id, "project_root": str(project),
                "locator": args.transcript, "processed_checkpoint": 0, "content_fingerprint": None,
            })
            if verified["fingerprint"] != args.covered_sha256:
                raise KnowledgeError("会话内容和确认覆盖的指纹不一致")
        result = archive(project, load_candidate(args.candidate))
        if verified is not None:
            from transcripts import TranscriptError, source_bytes
            from knowledge_writer import digest
            try:
                unchanged = digest(source_bytes(Path(verified["path"]))) == verified["fingerprint"]
            except TranscriptError:
                unchanged = False
            refs = {
                entry["path"]: {key: entry[key] for key in ("path", "sha256")}
                for task in result["tasks"] for entry in task["outputs"] + task["reused"]
            }
            recorded = unchanged and Queue(root).record_manual(
                args.agent, args.session_id, project, verified["path"], verified, list(refs.values()),
                identity(project)["project_id"], result["archive_status"], result["task_state"],
            )
            result["coverage_recorded"] = recorded
        return result
    if command == "migrate":
        return migrate(canonical_root(args.project), dry_run=not args.apply)
    if command == "finalize":
        project = canonical_root(args.project)
        candidate = load_candidate(args.candidate) if args.candidate else None
        if candidate is not None and not isinstance(candidate, dict):
            raise KnowledgeError("结项候选应为对象")
        verify_history = bool(args.mode == "retire" and args.history_reviewed and args.backup_dir)
        return finalize(
            project, args.mode, candidate,
            coverage=None if verify_history else coverage_for(root, project),
            verify_coverage=(lambda: coverage_for(root, project, verify=True)) if verify_history else None,
            backup_dir=args.backup_dir, include=args.include, dependencies_reviewed=args.dependencies_reviewed,
            history_reviewed=args.history_reviewed, icode_backup=args.icode_backup,
            icode_results=load_candidate(args.icode_results) if args.icode_results else None,
            include_submodules=args.include_submodules,
        )
    if command == "icode":
        from icode_readonly import discover
        return discover(canonical_root(args.project), skill_root=args.skill_root, data_root=args.data_root,
                        topic=args.topic)
    if command == "configure":
        project_root = canonical_root(args.project)
        project = str(project_root)

        def change(settings):
            if args.remove:
                settings["projects"].pop(project, None)
            else:
                options = settings["projects"].setdefault(project, {"allow_model": False})
                if options.get("checkout") != project_stamp(project_root):
                    options.clear()
                    options.update({"allow_model": False, "checkout": project_stamp(project_root)})
                if args.agent is not None:
                    options["agents"] = sorted(set(args.agent))
                if args.allow_model is not None:
                    options["allow_model"] = args.allow_model
                if args.runner_destination is not None:
                    options["runner_destination"] = args.runner_destination
                elif args.clear_runner_destination:
                    options.pop("runner_destination", None)
                if args.archive_on_compaction is not None:
                    options["archive_on_compaction"] = args.archive_on_compaction
                if args.fallback_runner is not None:
                    options["fallback_runners"] = list(dict.fromkeys(args.fallback_runner))
                elif args.clear_fallback:
                    options.pop("fallback_runners", None)
                if args.clear_icode:
                    options.pop("icode_skill_root", None)
                    options.pop("icode_data_root", None)
                if args.icode_skill_root is not None:
                    options["icode_skill_root"] = str(canonical_root(args.icode_skill_root))
                if args.icode_data_root is not None:
                    options["icode_data_root"] = str(canonical_root(args.icode_data_root))
        return update_config(root, change)["projects"].get(project, {"removed": project})
    if command == "probe-runner":
        return probe_runner(root, args.agent)
    if command == "import-history":
        if args.dry_run and args.enqueue:
            raise KnowledgeError("--dry-run 和 --enqueue 不能同时使用")
        if not args.session_id and args.start is None and args.before is None:
            raise KnowledgeError("补录必须指定会话 ID 或时间范围")
        if args.start is not None and args.before is not None and args.start >= args.before:
            raise KnowledgeError("起始日期须早于结束日期")
        project = canonical_root(args.project)
        found, coverage = historical(config(root), args.agent, project, start=args.start, end=args.before,
                                      session_id=args.session_id, limit=args.limit, after=args.after)
        results = [{"session_id": session, "path": str(path)} for session, path in found]
        if args.enqueue and results:
            queue = Queue(root)
            for entry in results:
                entry["job_id"] = queue.enqueue(args.agent, entry["session_id"], project, entry["path"],
                                                "historical_import", "historical_import", delay=0)
        return {"mode": "enqueue" if args.enqueue else "dry-run", "coverage": coverage, "sessions": results}
    if command == "drain":
        try:
            queue = Queue(root, create=False)
        except FileNotFoundError:
            return {"already_running": False, "processed": []}
        return drain(root, queue, limit=args.limit)
    try:
        queue = Queue(root, create=False)
    except FileNotFoundError:
        if command == "status":
            return []
        raise KnowledgeError("归档队列尚未初始化") from None
    if command == "status":
        project = canonical_root(args.project) if args.project else None
        return queue.list(args.job, project=project, limit=args.limit)
    if command == "retry":
        if not queue.retry(args.job):
            raise KnowledgeError("找不到可重试任务")
        return {"job_id": args.job, "status": "pending"}
    jobs = queue.list(args.job, limit=1)
    if not jobs:
        raise KnowledgeError("找不到指定任务")
    return cleanup_check(queue, config(root), jobs[0], reviewed=args.reviewed)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = execute(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        print(redact(str(error)), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
