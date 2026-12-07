"""从宿主的离线 JSONL 文件读取最小必要证据。"""

import glob
import json
import os
from pathlib import Path
import re
import stat

from archive_queue import authorized_project
from knowledge_writer import KnowledgeError, digest, directory, redact


SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
MAX_SOURCE = 16 * 1024 * 1024
MAX_PROMPT = 96 * 1024


class TranscriptError(KnowledgeError):
    def __init__(self, code, *, retryable=False, partial=False):
        super().__init__(code)
        self.retryable = retryable
        self.partial = partial


def roots_for(settings, agent):
    configured = settings.get("transcript_roots", {}).get(agent)
    if configured is None:
        if agent == "codex-cli":
            home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser()
            configured = [home / "sessions", home / "archived_sessions"]
        elif agent == "claude-cli":
            home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
            configured = [home / "projects"]
        else:
            configured = []
    return [Path(item).expanduser().resolve() for item in configured]


def within(path, roots):
    return path.is_absolute() and any(root in path.parents for root in roots)


def locate(settings, agent, session_id, locator):
    if not SESSION.fullmatch(session_id):
        raise TranscriptError("invalid_session_identity")
    roots = roots_for(settings, agent)
    path = Path(locator)
    resolved = path.resolve()
    if not within(path, roots) or not within(resolved, roots) or resolved.suffix != ".jsonl":
        raise TranscriptError("transcript_outside_roots")
    if path.is_file():
        return resolved
    # Codex 可能在会话结束后将 rollout 移至归档目录。
    if agent == "codex-cli":
        candidates = {candidate.resolve() for root in roots
                      for candidate in root.glob("**/" + glob.escape(path.name))
                      if candidate.is_file() and within(candidate.resolve(), roots)}
        if len(candidates) == 1:
            return candidates.pop()
        if candidates:
            raise TranscriptError("ambiguous_transcript_location")
    raise TranscriptError("transcript_missing", retryable=True)


def source_bytes(path):
    try:
        with directory(Path(path.anchor), path.parts[1:-1]) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise TranscriptError("not_a_regular_transcript")
                if before.st_size > MAX_SOURCE:
                    raise TranscriptError("transcript_size_limit", partial=True)
                content = stream.read(MAX_SOURCE + 1)
                after = os.fstat(stream.fileno())
            located = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    except OSError as error:
        raise TranscriptError("transcript_unreadable", retryable=True) from error
    if len(content) > MAX_SOURCE:
        raise TranscriptError("transcript_size_limit", partial=True)
    # atime 可能随读操作改变，是否稳定只看文件身份和写入相关字段。
    if len({(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) for info in (before, after, located)}) != 1:
        raise TranscriptError("transcript_changed_during_read", retryable=True)
    if not content or not content.endswith(b"\n"):
        raise TranscriptError("transcript_not_settled", retryable=True)
    return content


def source_records(raw):
    offset = 0
    for line in raw.splitlines(keepends=True):
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError()
        except (UnicodeError, ValueError) as error:
            raise TranscriptError("invalid_transcript_record", partial=True) from error
        yield offset, event
        offset += len(line)


def session_identity(agent, event):
    if agent == "codex-cli" and event.get("type") == "session_meta":
        metadata = event.get("payload", {})
        if isinstance(metadata, dict):
            return metadata.get("id"), metadata.get("cwd")
    if agent == "claude-cli" and event.get("type") in ("user", "assistant") and not event.get("isSidechain"):
        return event.get("sessionId"), event.get("cwd")
    return None, None


def message(agent, event):
    if agent == "codex-cli" and event.get("type") == "response_item":
        payload = event.get("payload", {})
        if isinstance(payload, dict):
            if payload.get("type") == "message":
                return payload.get("role"), payload.get("content")
            if payload.get("type") in ("function_call_output", "custom_tool_call_output"):
                return "tool", payload.get("output")
    if agent == "claude-cli" and event.get("type") in ("user", "assistant") and not event.get("isSidechain"):
        payload = event.get("message", {})
        if isinstance(payload, dict):
            return payload.get("role"), payload.get("content")
    return None, None


def extract_message(role, value):
    if isinstance(value, str):
        return value, False
    if not isinstance(value, list):
        return "", value is not None
    text = []
    omitted = False
    for block in value:
        if not isinstance(block, dict):
            omitted = True
            continue
        kind = block.get("type")
        if kind in ("input_text", "output_text", "text") and isinstance(block.get("text"), str):
            text.append(block["text"])
        elif kind == "tool_result":
            output, incomplete = extract_message("tool", block.get("content"))
            if output:
                text.append("[tool evidence] " + output[:6000])
            omitted |= incomplete or len(output) > 6000
        elif kind not in ("thinking", "redacted_thinking", "tool_use", "server_tool_use"):
            omitted = True
    return "\n".join(text), omitted


def read(settings, job):
    agent = job["agent"]
    path = locate(settings, agent, job["session_id"], job["locator"])
    raw = source_bytes(path)
    fingerprint = digest(raw)
    checkpoint = job["processed_checkpoint"]
    previous = job["content_fingerprint"]
    continuous = 0 < checkpoint <= len(raw) and digest(raw[:checkpoint]) == previous
    records = []
    identity_found = False
    omitted = False
    saw_message = False
    provider = None
    version = {"branch": None, "head": None, "dirty": None, "working_tree_fingerprint": None}
    for offset, event in source_records(raw):
        session_id, cwd = session_identity(agent, event)
        if agent == "codex-cli" and event.get("type") == "turn_context":
            context = event.get("payload")
            if isinstance(context, dict) and "cwd" in context:
                turn_root = context["cwd"]
                if not isinstance(turn_root, str) or str(
                    authorized_project(settings, turn_root, agent)
                ) != job["project_root"]:
                    raise TranscriptError("source_session_or_project_mismatch")
        if agent == "codex-cli" and event.get("type") == "compacted":
            # 压缩记录可能只剩摘要，需保留归档范围缺口。
            omitted = True
        if session_id is not None:
            if not isinstance(cwd, str) or session_id != job["session_id"] or str(
                authorized_project(settings, cwd, agent)
            ) != job["project_root"]:
                raise TranscriptError("source_session_or_project_mismatch")
            identity_found = True
            if agent == "codex-cli":
                observed_provider = event["payload"].get("model_provider")
                if observed_provider is not None:
                    if provider is not None and provider != observed_provider:
                        raise TranscriptError("source_provider_changed")
                    provider = observed_provider
                observed = event["payload"].get("git")
                if isinstance(observed, dict):
                    branch, head = observed.get("branch"), observed.get("commit_hash")
                    if isinstance(branch, str) and 0 < len(branch) < 256:
                        version["branch"] = redact(branch)
                    if isinstance(head, str) and re.fullmatch(r"[a-f0-9]{40,64}", head):
                        version["head"] = head
        role, content = message(agent, event)
        if role not in ("user", "assistant", "tool"):
            continue
        body, omitted_content = extract_message(role, content)
        saw_message |= bool(body)
        omitted |= omitted_content or (role == "tool" and len(body) > 6000)
        if body and (not continuous or offset >= checkpoint):
            records.append({"role": role, "text": redact(body[:6000] if role == "tool" else body)})
    if not identity_found:
        raise TranscriptError("source_identity_missing", retryable=True)
    if len(json.dumps(records, ensure_ascii=False).encode()) > MAX_PROMPT:
        raise TranscriptError("model_input_limit", partial=True)
    return {
        "path": str(path), "fingerprint": fingerprint, "length": len(raw),
        "continuous": continuous, "records": records, "omitted": omitted, "has_messages": saw_message,
        "version": version, "provider": provider if isinstance(provider, str) else None,
    }


def history_io_reason(kind, error):
    if isinstance(error, FileNotFoundError):
        return f"{kind}_missing"
    if isinstance(error, PermissionError):
        return f"{kind}_permission_denied"
    return f"{kind}_unreadable"


def history_entries(root, parts, after):
    prefix = "/".join(parts) + "/" if parts else ""
    if after is not None and prefix <= after and not after.startswith(prefix):
        return
    path = root.joinpath(*parts)
    try:
        with directory(Path(root.anchor), root.parts[1:] + parts) as parent:
            with os.scandir(parent) as entries:
                children = [(entry.name, entry.is_dir(follow_symlinks=False), entry.is_symlink())
                            for entry in entries]
    except OSError as error:
        if after is None or prefix > after:
            yield prefix, path, "directory", history_io_reason("directory", error)
        return

    for name, is_directory, is_link in sorted(children, key=lambda row: row[0] + ("/" if row[1] else "")):
        cursor = prefix + name
        if is_directory:
            yield from history_entries(root, (*parts, name), after)
        elif after is None or cursor > after:
            if is_link:
                yield cursor, path / name, "path", "symlink_not_scanned"
            elif name.endswith(".jsonl"):
                yield cursor, path / name, "transcript", None


def history_identity(agent, path, start, end):
    with directory(Path(path.anchor), path.parts[1:-1]) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (start is not None and info.st_mtime < start) or (end is not None and info.st_mtime >= end):
            return None
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise TranscriptError("not_a_regular_transcript")
            remaining = 256 * 1024
            while remaining:
                raw = stream.readline(remaining + 1)
                if not raw:
                    break
                if len(raw) > remaining:
                    raise TranscriptError("identity_header_limit")
                if not raw.endswith(b"\n"):
                    raise TranscriptError("transcript_not_settled")
                remaining -= len(raw)
                _, event = next(source_records(raw))
                session, cwd = session_identity(agent, event)
                if session is not None or cwd is not None:
                    if not isinstance(session, str) or not SESSION.fullmatch(session):
                        raise TranscriptError("invalid_session_identity")
                    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                        raise TranscriptError("source_project_identity_unknown")
                    return session, cwd
            if not remaining:
                raise TranscriptError("identity_header_limit")
    raise TranscriptError("source_identity_missing")


def historical(settings, agent, project, *, start=None, end=None, session_id=None, limit=30, after=None):
    if agent not in ("codex-cli", "claude-cli"):
        raise KnowledgeError("此宿主没有已验证的离线 Transcript 扫描入口")
    if authorized_project(settings, str(project), agent) != project:
        raise KnowledgeError("工程缺少补录授权配置")
    found = []
    coverage = {
        "scanned_files": 0, "unreadable": 0, "matched": 0, "project_identity_unknown": 0,
        "examined_entries": 0, "identified_files": 0, "date_filtered_files": 0,
        "duplicate_files": 0, "failures": [],
    }
    previous = None
    seen_roots, seen_sessions = set(), set()
    batch_limit = max(100, limit)
    for root_number, root in enumerate(roots_for(settings, agent)):
        if root in seen_roots:
            continue
        seen_roots.add(root)
        prefix = f"{root_number:04d}:"
        if after is not None and prefix < after and not after.startswith(prefix):
            continue
        boundary = after[len(prefix):] if after is not None and after.startswith(prefix) else None
        for suffix, path, kind, error in history_entries(root, (), boundary):
            cursor = prefix + suffix
            if len(found) >= limit or coverage["examined_entries"] >= batch_limit:
                reason = "matched_sessions" if len(found) >= limit else "examined_entries"
                return found, {**coverage, "limit_reached": True, "next_cursor": previous, "limit_reason": reason}
            previous = cursor
            coverage["examined_entries"] += 1
            if error:
                coverage["unreadable"] += 1
                coverage["failures"].append({"path": str(path), "kind": kind, "reason": error})
                continue
            coverage["scanned_files"] += 1
            try:
                identity = history_identity(agent, path, start, end)
                if identity is None:
                    coverage["scanned_files"] -= 1
                    coverage["date_filtered_files"] += 1
                    continue
                actual_id, cwd = identity
                authorized = authorized_project(settings, cwd, agent)
                coverage["identified_files"] += 1
                if (session_id and session_id != actual_id) or authorized != project:
                    continue
            except (OSError, RuntimeError, ValueError) as exc:
                reason = str(exc) if isinstance(exc, TranscriptError) else history_io_reason(kind, exc)
                if reason in ("invalid_session_identity", "source_project_identity_unknown",
                              "identity_header_limit", "source_identity_missing"):
                    coverage["project_identity_unknown"] += 1
                else:
                    coverage["unreadable"] += 1
                coverage["failures"].append({"path": str(path), "kind": kind, "reason": reason})
                continue
            if actual_id in seen_sessions:
                coverage["duplicate_files"] += 1
            else:
                seen_sessions.add(actual_id)
                found.append((actual_id, path))
                coverage["matched"] += 1
    return found, {**coverage, "limit_reached": False, "next_cursor": None, "limit_reason": None}
