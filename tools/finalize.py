"""记录项目结项，或在工程外创建并验证可恢复的源码快照。"""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import uuid

from knowledge_writer import (
    FINAL, OWNED_JSON, KnowledgeError, canonical_root, digest, directory, git, identity, json_bytes, locked,
    notes, put, read_file, read_text_document, rebuild_locked, redact, safe_parts, source_version,
    store_documents_locked,
)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def manifest_write(project, manifest):
    path = OWNED_JSON[1]
    previous = read_file(project, path)
    if previous is not None:
        existing = json.loads(previous)
        if existing.get("schema_version") != 1 or existing.get("project_id") != manifest["project_id"]:
            raise KnowledgeError("结项清单存在且身份不匹配")
    put(project, path, json_bytes(manifest), digest(previous) if previous is not None else None)


def document_baseline(final, project_id, version):
    try:
        metadata, _ = read_text_document(final)
    except UnicodeError:
        metadata = {}
    recorded = metadata.get("source_version")
    if (
        metadata.get("project_id") != project_id or not recorded
        or not recorded.get("head") or not recorded.get("working_tree_fingerprint")
        or not version.get("head") or not version.get("working_tree_fingerprint")
    ):
        return recorded, "final_document_source_unverified"
    return recorded, None if recorded == version else "final_document_source_changed"


def current_submodule_versions(project):
    """记录当前索引中实际可读的子模块及嵌套工作树版本。"""
    versions = {}
    index = git(project, "ls-files", "--stage", "-z")
    for row in git_paths(index):
        if not row.startswith("160000 "):
            continue
        relative = row.split("\t", 1)[1]
        parts = safe_parts(relative)
        child = project.joinpath(*parts)
        try:
            with directory(project, parts):
                raw_root = git(child, "rev-parse", "--show-toplevel")
                if raw_root and Path(os.fsdecode(raw_root.rstrip())).resolve() == child:
                    versions[relative] = source_version(child)
                    for name, version in current_submodule_versions(child).items():
                        versions[f"{relative}/{name}"] = version
                    continue
        except OSError:
            pass
        versions[relative] = None
    return versions


def icode_receipts(project, version, previous, submitted):
    if not isinstance(submitted, list) or len(submitted) > 2:
        raise KnowledgeError("iCode 结果须为列表，每项操作最多登记一次")
    pending = {}
    for result in previous:
        operation = result["operation"]
        if result["status"] == "failed":
            pending[operation] = {"operation": operation, "status": "failed", "reason": result["reason"]}
        else:
            pending[operation] = {"operation": operation, "status": "completed", "artifact_path": result["artifact_path"]}
    seen = set()
    for entry in submitted:
        if not isinstance(entry, dict) or entry.get("operation") not in ("doc", "bak"):
            raise KnowledgeError("iCode 结果的 operation 必须为 doc 或 bak")
        operation = entry["operation"]
        status = entry.get("status")
        if operation in seen or status not in ("completed", "failed"):
            raise KnowledgeError("iCode 结果重复或状态无效")
        seen.add(operation)
        field = "artifact_path" if status == "completed" else "reason"
        value = entry.get(field)
        if not isinstance(value, str) or not value.strip():
            raise KnowledgeError("iCode 结果缺少产物路径或失败原因")
        if status == "completed" and not Path(value).is_absolute():
            raise KnowledgeError("iCode 产物须使用实际绝对路径")
        pending[operation] = {"operation": operation, "status": status, field: value}

    verified = []
    for operation, entry in pending.items():
        if entry["status"] == "failed":
            verified.append({**entry, "reason": redact(entry["reason"])[:500]})
            continue
        path = entry["artifact_path"]
        row = {"operation": operation, "artifact_path": str(path)}
        try:
            if operation == "doc":
                row.update(verify_icode_doc(project, path, version))
            else:
                sources = artifact_paths(project, ".icode_output")
                snapshot = verify_icode_backup(project, path, sources)
                if not sources or snapshot["uncovered"]:
                    raise KnowledgeError("缺少工单产物或现有产物与快照有差异")
                row.update(snapshot)
            row["status"] = "verified"
        except KnowledgeError as error:
            row.update(status="unverified", reason=redact(str(error))[:500])
        except (OSError, ValueError):
            row.update(status="unverified", reason="无法回读并绑定当前工程的产物")
        verified.append(row)
    return verified


def verify_icode_doc(project, path, version):
    output = canonical_root(path)
    metadata_bytes = read_file(output, "_meta.json")
    metadata = json.loads(metadata_bytes) if metadata_bytes else None
    branch = version.get("branch")
    if (
        not isinstance(metadata, dict) or not isinstance(metadata.get("git_root"), str)
        or Path(metadata["git_root"]).resolve() != project or not version.get("head")
        or metadata.get("head_commit") != version["head"] or metadata.get("branch") != branch
        or version.get("dirty") is not False or metadata.get("stale_files") or metadata.get("unresolved_modules")
        or metadata.get("last_generated_commit") != version["head"]
    ):
        raise KnowledgeError("iCode 文档与当前已确认的源码基线无法绑定")
    worklist_bytes = read_file(output, "doc_worklist.json")
    if worklist_bytes is None:
        worklist_bytes = read_file(output, "_doc_worklist.json")
    worklist = json.loads(worklist_bytes) if worklist_bytes else {}
    items = worklist.get("items") if isinstance(worklist, dict) else None
    if not isinstance(items, list) or not items or not worklist.get("request_id") or any(
        not isinstance(item, dict) or item.get("status") not in ("done", "out_of_scope") for item in items
    ):
        raise KnowledgeError("iCode 工作清单缺失或仍有未完成的章节或模块")
    required = {"00_overview.md", "90_glossary.md", "99_code_facts_audit.md"}
    completed = set()
    for item in items:
        if item["status"] != "done" or item.get("kind") == "module_doc":
            continue
        target = item.get("target")
        if not isinstance(target, str) or Path(target).name != target or Path(target).suffix != ".md":
            raise KnowledgeError("iCode 工作清单的工程章节目标无效")
        completed.add(target)
    if not required <= completed:
        raise KnowledgeError("iCode 工作清单未确认全部固定章节")
    chapters = []
    chapter_hashes = metadata.get("chapter_sha256")
    if isinstance(chapter_hashes, dict):
        completed.update(chapter_hashes)
    for chapter in sorted(output.glob("*.md")):
        contents = read_file(output, chapter.name)
        if not contents or not contents.strip():
            raise KnowledgeError("iCode 章节缺失或为空")
        sha = digest(contents)
        if isinstance(chapter_hashes, dict) and chapter.name in chapter_hashes and chapter_hashes[chapter.name] != sha:
            raise KnowledgeError("iCode 文档章节指纹与产物不一致")
        chapters.append({"path": chapter.name, "sha256": sha})
    if not completed <= {chapter["path"] for chapter in chapters}:
        raise KnowledgeError("缺少 iCode 工作清单或文档元信息登记的工程章节")
    return {"metadata_sha256": digest(metadata_bytes), "worklist_sha256": digest(worklist_bytes),
            "chapters": chapters}


def finalize(project, mode, candidate=None, *, coverage=None, backup_dir=None, include=(),
             dependencies_reviewed=False, history_reviewed=False, icode_backup=None, icode_results=None,
             include_submodules=False, verify_coverage=None):
    if mode == "pause":
        if icode_results is not None or include_submodules:
            raise KnowledgeError("暂停模式不处理结项核验或源码备份")
        if candidate is None or not candidate.get("path", "").startswith(".ai/handoff/"):
            raise KnowledgeError("暂停归档需要一份项目交接候选")
        with locked(project):
            result = store_documents_locked(project, [candidate])
            rebuild_locked(project)
        return {"mode": "pause", "documents": result}
    if mode == "retire" and backup_dir is None:
        if icode_results is not None:
            raise KnowledgeError("iCode 结果请通过 close 或有备份目录的 retire 登记")
        return {"mode": "retire", "status": "assessment", **inventory(
            project, include, icode_backup=icode_backup, include_submodules=include_submodules
        )}
    if mode not in ("close", "retire"):
        raise KnowledgeError("未知结项模式")
    if mode == "close" and include_submodules:
        raise KnowledgeError("只有退役模式可以备份子模块")
    with locked(project):
        project_info = identity(project, persist=True)
        prior_manifest = read_file(project, OWNED_JSON[1])
        previous = json.loads(prior_manifest) if prior_manifest else {}
        if previous and previous.get("project_id") != project_info["project_id"]:
            raise KnowledgeError("结项清单与当前工程身份不符")
        version = source_version(project)
        dependencies = current_submodule_versions(project)
        if candidate is not None:
            if candidate.get("path") != FINAL:
                raise KnowledgeError("结项候选路径无效")
        if previous.get("status") == "READY_TO_RETIRE":
            manifest_write(project, {
                **previous, "status": "RETIRE_VERIFICATION_PENDING", "updated_at": now(),
                "missing": ["retirement_verification_pending"],
            })
        if candidate is not None:
            store_documents_locked(project, [candidate], allow_final=True, observed_version=version)
        final = read_file(project, FINAL)
        if final is None:
            raise KnowledgeError("先提供结项文档或完成 close")
        final_sha = digest(final)
        # 旧清单的文档校验和允许延续已有记录，新的清单单独保留上次复核的指纹。
        prior_sha = previous.get("final_document_reviewed_sha256")
        if "final_document_reviewed_sha256" not in previous:
            prior_sha = next((item["sha256"] for item in previous.get("documents", ()) if item["path"] == FINAL), None)
        reviewed_sha = final_sha if candidate is not None else prior_sha
        reviewed_dependencies = dependencies if candidate is not None else previous.get("final_document_dependencies", {})
        documents = [{key: row[key] for key in ("path", "sha256")} for row in notes(project, include_legacy=True)]
        documents.append({"path": FINAL, "sha256": final_sha})
        rebuild_locked(project)
        agents = set(coverage.get("sources", ())) if coverage else set()
        agents.update(agent.strip() for agent in (candidate or {}).get("source_agent", "").split(",") if agent.strip())
        agents.update(previous.get("source_agents", ()))
        final_version, final_error = document_baseline(final, project_info["project_id"], version)
        receipts = icode_receipts(project, version, previous.get("icode_results", []),
                                  [] if icode_results is None else icode_results)
        receipt_backup = next((item["artifact_path"] for item in receipts
                               if item["operation"] == "bak" and item["status"] == "verified"), None)
        if icode_backup and receipt_backup and Path(icode_backup).resolve() != Path(receipt_backup).resolve():
            raise KnowledgeError("iCode 结果与指定的备份快照不一致")
        icode_backup = icode_backup or receipt_backup
        report = inventory(
            project, include, icode_backup=icode_backup, include_submodules=include_submodules,
        ) if mode == "retire" or icode_backup else None
        manifest = {
            "schema_version": 1, "project_id": project_info["project_id"], "updated_at": now(),
            "source_agents": sorted(agents),
            "source_version": version, "final_document_source_version": final_version, "documents": documents,
            "final_document_reviewed_sha256": reviewed_sha, "final_document_dependencies": reviewed_dependencies,
            "dependency_versions": dependencies,
            "session_coverage": coverage if coverage is not None else {"status": "not_scanned"},
            "backup": None, "status": "CLOSED_LOCAL",
            "icode_backup": report["icode_backup"] if report else None,
            "icode_results": receipts,
            "missing": [] if history_reviewed else ["historical_session_coverage_not_verified"],
        }
        manifest["missing"].extend(f"icode_{item['operation']}_{item['status']}" for item in receipts
                                   if item["status"] != "verified")
        if final_error:
            manifest["missing"].append(final_error)
        elif final_sha != reviewed_sha:
            manifest["missing"].append("final_document_not_reviewed")
        if dependencies != reviewed_dependencies or any(value is None for value in dependencies.values()):
            manifest["missing"].append("final_document_dependencies_changed_or_unverified")
        if mode == "retire":
            manifest["status"] = "RETIRE_VERIFICATION_PENDING"
            manifest_write(project, manifest)
            try:
                backup = create_backup(project, backup_dir, report)
            except (OSError, KnowledgeError, subprocess.SubprocessError) as error:
                manifest["status"] = "RETIRE_VERIFICATION_FAILED"
                manifest["missing"].append("backup_or_recovery_verification_failed")
                manifest["retirement_error"] = redact(str(error))[:500]
                manifest_write(project, manifest)
                raise
            if icode_backup:
                remaining = inventory(project, include, icode_backup=icode_backup, include_submodules=include_submodules)
                manifest["icode_backup"] = remaining["icode_backup"]
                report["blocking_items"] = sorted(set(report["blocking_items"] + remaining["blocking_items"]))
            manifest["backup"] = backup
            manifest["missing"].extend(report["blocking_items"])
            if read_file(project, FINAL) != final:
                manifest["missing"].append("final_document_changed_during_retirement")
            if (
                report["source_version"] != version or source_version(project) != version
                or current_submodule_versions(project) != dependencies
            ):
                manifest["missing"].append("source_changed_during_retirement")
            if not dependencies_reviewed:
                manifest["missing"].append("dependencies_and_environment_not_reviewed")
            if verify_coverage is not None:
                coverage = verify_coverage()
                manifest["session_coverage"] = coverage or {"status": "not_scanned"}
                manifest["source_agents"] = sorted(agents | set((coverage or {}).get("sources", ())))
        if coverage and (coverage.get("outstanding_jobs") or coverage.get("inventory_truncated")):
            manifest["missing"].append("archive_queue_contains_unverified_items")
        if mode == "retire":
            manifest["status"] = "READY_TO_RETIRE" if not manifest["missing"] else "BACKUP_VERIFIED_REVIEW_REQUIRED"
        manifest_write(project, manifest)
    return {"mode": mode, "manifest_path": OWNED_JSON[1], **manifest}


def git_paths(raw):
    return [os.fsdecode(part) for part in (raw or b"").split(b"\0") if part]


def artifact_paths(project, relative):
    base = project.joinpath(*safe_parts(relative))

    def unreadable(error):
        raise error

    try:
        with directory(project, safe_parts(relative)[:-1]):
            if base.is_symlink() or base.is_file():
                return {relative}
            if not base.exists():
                return set()
            files = set()
            for current, subdirs, names in os.walk(base, onerror=unreadable, followlinks=False):
                parent = Path(current)
                files.update((parent / name).relative_to(project).as_posix() for name in names)
                files.update((parent / name).relative_to(project).as_posix() for name in subdirs
                             if (parent / name).is_symlink())
                if ".git" in subdirs:
                    subdirs.remove(".git")
            return files
    except FileNotFoundError:
        return set()


def inventory(project, include, *, icode_backup=None, include_submodules=False):
    git_root_found = git(project, "rev-parse", "--show-toplevel")
    actual_root = Path(os.fsdecode(git_root_found.rstrip())).resolve() if git_root_found else None
    version = source_version(project) if actual_root == project else None
    tracked, untracked, submodules, lfs, reflog_only = [], [], [], [], []
    refs = []
    blocking = []
    if version is not None:
        from retire_git_dependencies import submodule_paths
        raw_refs = git(project, "for-each-ref", "--format=%(refname)%09%(objectname)")
        if raw_refs is None:
            raise KnowledgeError("无法读取需要备份的本地 Git 引用")
        refs = raw_refs.decode().splitlines()
        expected_refs = dict(row.split("\t", 1) for row in refs)
        if version["head"]:
            expected_refs["HEAD"] = version["head"]
        tracked = git_paths(git(project, "ls-files", "--cached", "-z"))
        submodules = submodule_paths(project, allow_unborn=not version["head"],
                                    expected_refs=expected_refs if version["head"] else None)
        untracked = [
            path for path in git_paths(git(project, "ls-files", "-z", "--others", "--exclude-standard"))
            if not path.startswith((".ai/", ".codex/handoff/", ".codex/context/", ".icode_output/"))
        ]
        if tracked:
            proc = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-C", str(project), "check-attr", "-z", "--stdin",
                 "filter"], input=b"\0".join(os.fsencode(path) for path in tracked) + b"\0",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
            )
            if proc.returncode == 0:
                attrs = git_paths(proc.stdout)
                lfs = [path for path, value in zip(attrs[::3], attrs[2::3]) if value == "lfs"]
            else:
                blocking.append("lfs_attributes_not_verified")
        reflog = git(project, "rev-list", "--reflog", "--not", "--all", "HEAD")
        if reflog is None:
            blocking.append("reflog_coverage_unverified")
        else:
            # HEAD 也可能处于 detached 状态，备份会显式包括它。
            reflog_only = reflog.decode().splitlines()
            if reflog_only:
                blocking.append("reflog_only_commits_need_separate_backup")
    selected = set()
    for path in include:
        if ".git" in safe_parts(path):
            raise KnowledgeError("请选用专门的 Git 或 iCode 备份入口")
        if path == ".icode_output":
            selected.update(artifact_paths(project, path))
        else:
            selected.add(path)
    if not version:
        blocking.append("root_has_no_git_inventory_review_required")
    elif not version["head"]:
        blocking.append("git_head_unavailable")
    elif version["working_tree_fingerprint"] is None:
        blocking.append("working_tree_fingerprint_unavailable")
    if untracked and any(path not in selected for path in untracked):
        blocking.append("unreviewed_untracked_files")
    if submodules and not include_submodules:
        blocking.append("submodule_repositories_need_separate_backup")
    knowledge = set().union(*(artifact_paths(project, path) for path in (
        ".ai", ".codex/handoff", ".codex/context",
    )))
    knowledge = {path for path in knowledge if path != ".ai/icontext/.write.lock"
                 and not Path(path).name.startswith(".icontext-")}
    icode_uncovered = artifact_paths(project, ".icode_output") - selected - set(tracked)
    verified_icode = verify_icode_backup(project, icode_backup, icode_uncovered) if icode_backup else None
    if verified_icode is not None:
        icode_uncovered = set(verified_icode["uncovered"])
    if icode_uncovered:
        blocking.append("icode_artifacts_need_explicit_backup")
    paths = sorted((set(tracked) | selected | knowledge) - set(submodules))
    return {
        "source_version": version, "paths": paths, "explicit_includes": sorted(selected),
        "untracked": untracked, "submodules": submodules, "lfs_files": lfs,
        "git_refs": refs, "reflog_only": reflog_only, "icode_uncovered": sorted(icode_uncovered),
        "icode_backup": verified_icode, "blocking_items": blocking, "include_submodules": include_submodules,
    }


def file_digest(path):
    if path.is_symlink():
        return {"type": "symlink", "sha256": digest(os.fsencode(os.readlink(path)))}
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise KnowledgeError("备份范围只能包含普通文件和符号链接")
        content = hashlib.sha256()
        for chunk in iter(lambda: stream.read(65536), b""):
            content.update(chunk)
    return {"type": "file", "sha256": content.hexdigest(), "mode": stat.S_IMODE(info.st_mode)}


def verify_icode_backup(project, snapshot, sources):
    snapshot = canonical_root(snapshot)
    if snapshot == project or project in snapshot.parents:
        raise KnowledgeError("iCode 快照必须位于工程之外")
    manifest = read_file(snapshot, "MANIFEST.json")
    metadata = json.loads(manifest) if manifest else {}
    if (
        not isinstance(metadata, dict) or metadata.get("command") != "bak"
        or metadata.get("snapshot") != snapshot.name or not isinstance(metadata.get("source_path"), str)
        or Path(metadata["source_path"]).resolve() != project
    ):
        raise KnowledgeError("iCode 快照没有绑定到当前工程")
    failed = []
    for source in sorted(sources):
        parts = safe_parts(source)
        try:
            with directory(project, parts[:-1]), directory(snapshot, parts[1:-1]):
                if file_digest(project.joinpath(*parts)) != file_digest(snapshot.joinpath(*parts[1:])):
                    failed.append(source)
        except OSError:
            failed.append(source)
    return {"path": str(snapshot), "manifest_sha256": digest(manifest),
            "matched_files": len(sources) - len(failed), "uncovered": failed}


def run_git(cwd, *args, allowed=(0,)):
    environment = dict(os.environ)
    environment.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0", "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "file",
        "GIT_NO_REPLACE_OBJECTS": "1",
    })
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                             "-C", str(cwd), *map(str, args)], env=environment,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
    if result.returncode not in allowed:
        raise KnowledgeError(f"Git {args[0]} 备份或恢复验证失败")
    return result.stdout


def create_backup(project, backup_dir, report):
    external = canonical_root(backup_dir)
    if external == project or project in external.parents:
        raise KnowledgeError("备份目标必须在工程之外")
    name = "icontext-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    published = external / name
    with tempfile.TemporaryDirectory(prefix=".icontext-backup-", dir=external) as temp:
        temp = Path(temp)
        assembly = temp / "backup"
        assembly.mkdir(mode=0o700)
        dependencies = []
        source = report["source_version"]
        if report.get("include_submodules") and source and source["head"]:
            from retire_git_dependencies import backup_submodules
            expected_refs = dict(row.split("\t", 1) for row in report["git_refs"])
            expected_refs["HEAD"] = report["source_version"]["head"]
            dependencies = backup_submodules(
                project, report["submodules"], assembly / "submodules", expected_refs=expected_refs,
            )
        snapshot = assembly / "workspace"
        snapshot.mkdir(mode=0o700)
        records = []
        for relative in report["paths"]:
            parts = safe_parts(relative)
            origin = project.joinpath(*parts)
            dest = snapshot.joinpath(*parts)
            try:
                with directory(project, parts[:-1]):
                    before = file_digest(origin)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(origin, dest, follow_symlinks=False)
                    if before != file_digest(origin) or before != file_digest(dest):
                        raise KnowledgeError("源文件在备份期间发生变化")
            except FileNotFoundError:
                if relative in report["explicit_includes"]:
                    raise KnowledgeError(f"备份输入不存在: {relative}") from None
                if dest.exists() or dest.is_symlink():
                    raise KnowledgeError("源文件在备份期间发生变化") from None
                before = {"type": "deleted"}
            records.append({"path": relative, **before})
        recovered = temp / "recovered" / "working-files"
        shutil.copytree(snapshot, recovered, symlinks=True)
        for record in records:
            restored = recovered / record["path"]
            if record["type"] == "deleted":
                if restored.exists() or restored.is_symlink():
                    raise KnowledgeError("恢复后已删除文件意外存在")
            elif file_digest(restored) != {key: val for key, val in record.items() if key != "path"}:
                raise KnowledgeError("工程文件恢复指纹不一致")
        git_details = None
        lfs = None
        if source and source["head"]:
            from retire_lfs import backup_lfs
            bundle = assembly / "source.bundle"
            run_git(project, "bundle", "create", bundle, "--all", "HEAD")
            run_git(project, "bundle", "verify", bundle)
            expected = dict(row.split("\t", 1) for row in report["git_refs"])
            heads = dict(line.split()[::-1] for line in run_git(project, "bundle", "list-heads", bundle).decode().splitlines())
            if heads != {**expected, "HEAD": source["head"]}:
                raise KnowledgeError("备份缺少本地 Git 引用")
            archived_files = [row["path"] for row in records if row["type"] == "file"]
            lfs = backup_lfs(project, assembly / "lfs", archived_files, working_root=snapshot)
            if not lfs["verified"] or lfs["source_refs"] != heads:
                raise KnowledgeError("LFS 对象与 Git bundle 引用基线不一致")
            git_restore = temp / "recovered" / "git"
            run_git(temp, "clone", "--no-checkout", "--template=", bundle, git_restore)
            run_git(git_restore, "cat-file", "-e", source["head"] + "^{commit}")
            patch = run_git(project, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary", "HEAD")
            if patch:
                index = assembly / "staged.patch"
                index.write_bytes(patch)
                run_git(git_restore, "read-tree", source["head"])
                run_git(git_restore, "apply", "--cached", "--binary", index)
                if run_git(git_restore, "diff", "--cached", "--no-ext-diff", "--no-textconv",
                           "--binary", source["head"]) != patch:
                    raise KnowledgeError("暂存区恢复结果不一致")
            if source_version(project) != source:
                raise KnowledgeError("源码版本在备份期间发生变化")
            git_details = {"path": bundle.name, **file_digest(bundle), "head": source["head"],
                           "refs": expected, "staged_state_verified": bool(patch)}
        metadata = {"schema_version": 1, "verified_at": now(), "files": records, "git": git_details,
                    "submodules": dependencies, "lfs": lfs,
                    "uncovered": report["blocking_items"], "recovery_test": "isolated_copy_and_git_readback"}
        (assembly / "manifest.json").write_bytes(json_bytes(metadata))
        os.rename(assembly, published)
    return {"path": str(published), "files_verified": len(records), "git_verified": git_details is not None,
            "submodules_verified": len(dependencies),
            "lfs_objects_verified": len(lfs["objects"]) if lfs else None,
            "manifest_sha256": digest(json_bytes(metadata))}
