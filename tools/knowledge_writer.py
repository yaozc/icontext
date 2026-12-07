"""iContext 的本地知识写入、索引和迁移。"""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid


MAX_DOCUMENT = 256 * 1024
KINDS = ("handoff", "context")
OWNED_JSON = (".ai/icontext/project.json", ".ai/icontext/archive/manifest.json")
FINAL = ".ai/icontext/archive/PROJECT_FINAL.md"
INDEX = ".ai/icontext/INDEX.md"
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|\Z)"
    r"|\b(?:sk-[a-zA-Z0-9_-]{16,}|gh[pousr]_[a-zA-Z0-9_]{20,}|github_pat_[a-zA-Z0-9_]{20,}"
    r"|AKIA[A-Z0-9]{16}|xox[baprs]-[a-zA-Z0-9-]{15,})\b"
    r"|(?im:((?:authorization\s*:\s*bearer\s+|\b(?:password|api[_-]?key|access[_-]?token|client[_-]?secret)"
    r"\s*[:=]\s*[\"']?))[a-z0-9_/+=.\-]{8,})"
)


class KnowledgeError(ValueError):
    pass


class Conflict(KnowledgeError):
    pass


def redact(text):
    return SECRET.sub(lambda match: (match[1] or "") + "[REDACTED]", text)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checkout_identity(root):
    info = root.stat()
    return digest(os.fsencode(root) + f"\0{info.st_dev}:{info.st_ino}".encode())[:24]


def canonical_root(project):
    root = Path(project).resolve(strict=True)
    if not root.is_dir():
        raise KnowledgeError("工程根必须是已存在的目录")
    return root


def git(root, *args):
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def source_version(root):
    head = git(root, "rev-parse", "HEAD")
    branch = git(root, "branch", "--show-current")
    excluded = [".", ":(exclude).ai", ":(exclude).codex/handoff",
                ":(exclude).codex/context", ":(exclude).icode_output"]
    status = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *excluded)
    changes = git(root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--", *excluded)
    staged = git(root, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--", *excluded)
    fingerprint = None
    if status is not None and changes is not None and staged is not None:
        source = hashlib.sha256(status + b"\0" + changes + b"\0" + staged)
        try:
            for row in status.split(b"\0"):
                if row.startswith(b"?? "):
                    parts = safe_parts(os.fsdecode(row[3:]))
                    with directory(root, parts[:-1]) as parent:
                        info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                        if stat.S_ISLNK(info.st_mode):
                            source.update(os.fsencode(os.readlink(parts[-1], dir_fd=parent)))
                        elif stat.S_ISREG(info.st_mode):
                            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                            with os.fdopen(fd, "rb") as stream:
                                for chunk in iter(lambda: stream.read(65536), b""):
                                    source.update(chunk)
            fingerprint = source.hexdigest()
        except OSError:
            pass
    return {
        "branch": branch.decode().strip() or "(detached)" if branch is not None else None,
        "head": head.decode().strip() if head else None,
        "dirty": bool(status) if status is not None else None,
        "working_tree_fingerprint": fingerprint,
    }


def safe_parts(path):
    if not isinstance(path, str) or "\\" in path or "\x00" in path:
        raise KnowledgeError("目标必须是工程相对路径")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise KnowledgeError("目标必须是规范工程相对路径")
    return parts


def note_path(path, legacy=False):
    parts = safe_parts(path)
    roots = (".ai", ".codex") if legacy else (".ai",)
    if (
        len(parts) < 3 or parts[0] not in roots or parts[1] not in KINDS
        or any(part.startswith(".") for part in parts[2:])
        or not parts[-1].endswith(".md")
    ):
        raise KnowledgeError("目标不在知识文档白名单")
    return parts


@contextmanager
def directory(root, parts, create=False):
    descriptor = os.open(root, DIRECTORY_FLAGS)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def read_at(parent, name, limit=MAX_DOCUMENT):
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise KnowledgeError("仅支持大小受限的普通文件")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise KnowledgeError("文件超过大小限制")
    return data


def read_file(root, relative):
    parts = safe_parts(relative)
    try:
        with directory(root, parts[:-1]) as descriptor:
            return read_at(descriptor, parts[-1])
    except FileNotFoundError:
        return None


@contextmanager
def locked(root):
    with directory(root, [".ai", "icontext"], create=True) as parent:
        lock = os.open(".write.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                       dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(lock).st_mode):
                raise KnowledgeError("写入锁不是普通文件")
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock)


def current_at(parent, name):
    try:
        return read_at(parent, name)
    except FileNotFoundError:
        return None


def write_at(parent, name, data, expected):
    current = current_at(parent, name)
    if (digest(current) if current is not None else None) != expected:
        raise Conflict("文件指纹已变化或目标已存在")
    if current == data:
        return False
    temp = ".icontext-" + uuid.uuid4().hex
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if current_at(parent, name) != current:
            raise Conflict("文件在写入前被外部编辑")
        if current is None:
            try:
                # 不覆盖在两次检查之间由非协作进程建出的文件。
                os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            except FileExistsError as error:
                raise Conflict("目标已经创建") from error
        else:
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        return True
    finally:
        try:
            os.unlink(temp, dir_fd=parent)
        except FileNotFoundError:
            pass


def put(root, relative, data, expected):
    if len(data) > MAX_DOCUMENT:
        raise KnowledgeError("候选文档超过大小限制")
    parts = safe_parts(relative)
    with directory(root, parts[:-1], create=True) as parent:
        try:
            return write_at(parent, parts[-1], data, expected)
        except Conflict as error:
            raise Conflict(f"{relative}: {error}") from error


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def identity(root, *, persist=False, reset=False):
    marker = OWNED_JSON[0]
    current = read_file(root, marker)
    shared = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    common = Path(os.fsdecode(shared.rstrip())).resolve() if shared else None
    shared_root = common.parent if common and common.name == ".git" else None
    if current is not None and not reset:
        record = json.loads(current)
    else:
        inherited = read_file(shared_root, marker) if shared_root and shared_root != root and not reset else None
        if inherited is not None:
            record = json.loads(inherited)
        else:
            initial = (uuid.uuid5(uuid.NAMESPACE_URL, "icontext:" + str(common))
                       if common and not reset else uuid.uuid4() if persist else None)
            record = {"schema_version": 1, "project_id": str(initial) if initial else None}
            if initial is None:
                return {**record, "checkout_id": checkout_identity(root)}
    if record.get("schema_version") != 1 or str(uuid.UUID(record["project_id"])) != record["project_id"]:
        raise KnowledgeError("工程身份格式不受支持")
    if persist and (current is None or reset):
        put(root, marker, json_bytes(record), digest(current) if current else None)
    return {**record, "checkout_id": checkout_identity(root)}


def read_text_document(raw):
    text = raw.decode("utf-8")
    if not text.startswith("---\n"):
        return {}, text
    front, separator, body = text[4:].partition("\n---\n")
    if not separator:
        return {}, text
    try:
        metadata = dict((key, json.loads(value)) for line in front.splitlines()
                        for key, value in [line.split(":", 1)])
    except (ValueError, TypeError):
        return {}, text
    if metadata.get("icontext_version") != 1 or any(
        not isinstance(metadata.get(field), str) for field in ("title", "summary", "scope")
    ) or not isinstance(metadata.get("source_version"), dict) or not isinstance(metadata.get("tags"), list) or any(
        not isinstance(tag, str) for tag in metadata["tags"]
    ):
        return {}, text
    return metadata, body


def safe_label(value):
    return re.sub(r"[\r\n|<>\[\]]+", " ", value).strip()


def note_source_version(metadata):
    version = metadata.get("source_version", {})
    branch, head = version.get("branch"), version.get("head")
    dirty, fingerprint = version.get("dirty"), version.get("working_tree_fingerprint")
    has_fingerprint = isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
    return {
        "branch": redact(branch) if isinstance(branch, str) and branch else None,
        "head": head if isinstance(head, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head) else None,
        "dirty": dirty if isinstance(dirty, bool) else None,
        "working_tree_fingerprint": fingerprint if has_fingerprint else None,
    }


def notes(root, include_legacy=False):
    for namespace in ((".ai", ".codex") if include_legacy else (".ai",)):
        for kind in KINDS:
            base = root / namespace / kind
            try:
                with directory(root, [namespace, kind]):
                    pass
            except OSError:
                continue
            for path in sorted(base.rglob("*.md")):
                relative = path.relative_to(root).as_posix()
                try:
                    note_path(relative, legacy=True)
                    raw = read_file(root, relative)
                    if raw is None:
                        continue
                    metadata, body = read_text_document(raw)
                except (OSError, UnicodeError, KnowledgeError):
                    continue
                heading = next((line[2:] for line in body.splitlines() if line.startswith("# ")), path.stem)
                summary = next((line.strip() for line in body.splitlines()
                                if line.strip() and not line.startswith("#")), "")
                version = note_source_version(metadata)
                yield {
                    "path": relative, "kind": kind, "sha256": digest(raw),
                    "title": redact(metadata.get("title") or heading),
                    "summary": redact(metadata.get("summary") or summary[:180]),
                    "tags": [redact(tag) for tag in metadata.get("tags", [])], "scope": metadata.get("scope") or "checkout",
                    "branch": version["branch"], "source_version": version, "body": body,
                    "checkout_id": metadata.get("checkout_id"),
                    "project_id": metadata.get("project_id"),
                }


def note_applicability(entry, current, project):
    version = entry["source_version"]
    if entry["project_id"] and project["project_id"] and entry["project_id"] != project["project_id"]:
        return "different_project"
    if entry["checkout_id"] and entry["checkout_id"] != project["checkout_id"]:
        return "different_checkout"
    if entry["scope"] == "branch":
        if not version["branch"] or not current["branch"]:
            return "unknown_version"
        if version["branch"] != current["branch"]:
            return "different_branch"
    if not version["head"] or not current["head"]:
        return "unknown_version"
    if version["head"] != current["head"]:
        return "different_revision"
    fingerprint = version["working_tree_fingerprint"]
    current_fingerprint = current["working_tree_fingerprint"]
    if fingerprint and current_fingerprint:
        return "review" if fingerprint == current_fingerprint else "different_worktree"
    return "review" if version["dirty"] is False and current["dirty"] is False else "unknown_version"


def recall(root, topic, limit=10):
    query = topic.casefold().strip()
    terms = query.split()
    current = source_version(root)
    try:
        project = identity(root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        project = {"project_id": None, "checkout_id": checkout_identity(root)}
    ranked = []
    topics = {}
    priority = {"review": 0, "unknown_version": 1, "different_revision": 2, "different_worktree": 2}
    for entry in notes(root, include_legacy=True):
        body = entry.pop("body")
        entry["applicability"] = note_applicability(entry, current, project)
        entry.pop("project_id")
        group = None
        if entry["kind"] == "context" and entry["applicability"] in priority:
            # 主题名与所在目录是同题线索，分支及 checkout 保持独立。
            scope = entry["scope"]
            qualifier = {"branch": entry["branch"], "checkout": entry["checkout_id"]}.get(scope)
            path = entry["path"].split("/", 2)[-1]
            group = (scope, qualifier if isinstance(qualifier, str) else None, path.rpartition("/")[0],
                     " ".join(entry["title"].casefold().split()))
        body_sha = digest(body.strip().encode())
        tags = {tag.casefold().strip() for tag in entry["tags"]}
        if group is not None:
            topics.setdefault(group, []).append((entry, body_sha, tags))
        header = " ".join((entry["path"], entry["title"], entry["summary"], *entry["tags"])).casefold()
        score = 10 * (bool(query) and query in header)
        searchable_body = body.casefold()
        score += sum(3 * (term in header) + (term in searchable_body) for term in terms)
        if score or not terms:
            ranked.append((entry, score, group, body_sha, tags))
    ranked.sort(key=lambda row: (priority.get(row[0]["applicability"], 3), -row[1],
                                 not row[0]["path"].startswith(".ai/"), row[0]["path"]))
    results, seen = [], set()
    for entry, _, group, body_sha, tags in ranked:
        if len(results) >= limit:
            break
        key = (entry["kind"], entry["sha256"])
        if key in seen:
            continue
        seen.add(key)
        peers = {}
        for other, other_body, other_tags in topics.get(group, ()):
            if body_sha == other_body or (tags and other_tags and tags.isdisjoint(other_tags)):
                continue
            peers.setdefault(other_body, other["path"])
            if len(peers) == 10:
                break
        entry["conflicts_with"] = sorted(peers.values())
        results.append(entry)
    return results


def rebuild_locked(root):
    lines = ["# iContext 工程知识索引", "", "索引可用工具重建。使用前核对当前源码和证据。", "",
             "| 标题 | 摘要 | 标签 | 作用域 | 工程相对路径 |", "| --- | --- | --- | --- | --- |"]
    seen = set()
    for item in notes(root, include_legacy=True):
        key = (item["kind"], item["sha256"])
        if key in seen:
            continue
        seen.add(key)
        fields = [item["title"], item["summary"], ", ".join(item["tags"]), item["scope"], item["path"]]
        lines.append("| " + " | ".join(safe_label(str(field)) for field in fields) + " |")
    data = (redact("\n".join(lines)) + "\n").encode()
    old = read_file(root, INDEX)
    put(root, INDEX, data, digest(old) if old is not None else None)


def rebuild(root):
    with locked(root):
        rebuild_locked(root)
    return INDEX


def validate_document(candidate, *, allow_final=False):
    if not isinstance(candidate, dict) or set(candidate) != {
        "path", "markdown", "expected_sha256", "title", "summary", "tags", "scope", "source_agent",
    }:
        raise KnowledgeError("候选文档字段不符合协议")
    path = candidate["path"]
    if not (allow_final and path == FINAL):
        parts = note_path(path)
        if parts[1] == "handoff" and candidate["scope"] != "checkout":
            raise KnowledgeError("交接须使用 checkout 作用域")
    expected = candidate["expected_sha256"]
    if expected is not None and (not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected)):
        raise KnowledgeError("expected_sha256 必须为 SHA256 或 null")
    for field, maximum in (("title", 200), ("summary", 500), ("source_agent", 60)):
        value = candidate[field]
        if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\n" in value:
            raise KnowledgeError(f"{field} 无效")
    tags = candidate["tags"]
    if not isinstance(tags, list) or len(tags) > 20 or any(
        not isinstance(tag, str) or not tag.strip() or len(tag) > 60 or "\n" in tag for tag in tags
    ):
        raise KnowledgeError("tags 无效")
    if candidate["scope"] not in ("project", "branch", "checkout"):
        raise KnowledgeError("scope 无效")
    body = candidate["markdown"]
    if not isinstance(body, str) or not body.strip() or "\x00" in body or len(body.encode()) > MAX_DOCUMENT:
        raise KnowledgeError("Markdown 内容为空或超过限制")
    if SECRET.search(path):
        raise KnowledgeError("路径疑似含凭据")
    return candidate


def store_documents_locked(root, candidates, *, allow_final=False, observed_version=None):
    candidates = [validate_document(candidate, allow_final=allow_final) for candidate in candidates]
    if len({candidate["path"] for candidate in candidates}) != len(candidates):
        raise KnowledgeError("候选包含重复路径")
    project = identity(root, persist=bool(candidates))
    version = source_version(root) if observed_version is None else observed_version
    prepared = []
    for candidate in candidates:
        path = candidate["path"]
        old = read_file(root, path)
        meta = {
            "icontext_version": 1, "project_id": project["project_id"],
            "source_version": version,
            **{key: redact(candidate[key]) for key in ("title", "summary", "scope", "source_agent")},
            "tags": [redact(tag) for tag in candidate["tags"]],
        }
        if meta["scope"] == "checkout":
            meta["checkout_id"] = project["checkout_id"]
        body = redact(candidate["markdown"].strip()) + "\n"
        header = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in meta.items())
        data = f"---\n{header}\n---\n{body}".encode()
        expected = candidate["expected_sha256"]
        if old != data and (digest(old) if old is not None else None) != expected:
            raise Conflict(f"{path}: 文件指纹已变化或目标已存在")
        if len(data) > MAX_DOCUMENT:
            raise KnowledgeError("候选文档超过大小限制")
        prepared.append((path, old, data, expected))
    result = []
    for path, old, data, expected in prepared:
        changed = old != data and put(root, path, data, expected)
        result.append({"path": path, "sha256": digest(data), "changed": changed})
    return result


def apply(root, candidates, *, observed_version=None, expected_checkout=None):
    if not isinstance(candidates, list) or len(candidates) > 30:
        raise KnowledgeError("候选文档必须为列表，且至多 30 项")
    if not candidates:
        return []
    if expected_checkout is not None and checkout_identity(root) != expected_checkout:
        raise Conflict("写入前工程身份已变化")
    with locked(root):
        if expected_checkout is not None and checkout_identity(root) != expected_checkout:
            raise Conflict("获得写入锁后工程身份已变化")
        result = store_documents_locked(root, candidates, observed_version=observed_version)
        rebuild_locked(root)
    return result


def fingerprint(root, relative):
    if relative != FINAL:
        note_path(relative, legacy=True)
    current = read_file(root, relative)
    return digest(current) if current is not None else None


def migrate(root, dry_run=True):
    def run():
        results = []
        for note in notes(root, include_legacy=True):
            source = note["path"]
            if not source.startswith(".codex/"):
                continue
            target = ".ai/" + source.split("/", 1)[1]
            raw = read_file(root, source)
            if raw is None:
                continue
            content = redact(raw.decode()).encode()
            existing = read_file(root, target)
            status = "exists" if existing == content else "conflict" if existing is not None else "ready"
            if status == "ready" and not dry_run:
                put(root, target, content, None)
                status = "copied"
            results.append({"from": source, "to": target, "status": status})
        return results
    if dry_run:
        return run()
    with locked(root):
        results = run()
        if any(item["status"] == "copied" for item in results):
            identity(root, persist=True)
            rebuild_locked(root)
        return results


def load_candidate(path):
    with (open(path, "rb") if path != "-" else os.fdopen(os.dup(0), "rb")) as stream:
        raw = stream.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise KnowledgeError("候选 JSON 超过 2 MiB")
    return json.loads(raw)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=".", help="实际工程根")
    subcommands = parser.add_subparsers(dest="command", required=True)
    update = subcommands.add_parser("apply")
    update.add_argument("candidate", help="JSON 文档列表，- 从标准输入读取")
    query = subcommands.add_parser("recall")
    query.add_argument("topic", nargs="?", default="")
    query.add_argument("--limit", type=int, default=10)
    index = subcommands.add_parser("index")
    info = subcommands.add_parser("identity")
    info.add_argument("--init", action="store_true")
    info.add_argument("--reset", action="store_true")
    sha = subcommands.add_parser("fingerprint")
    sha.add_argument("path")
    args = parser.parse_args(argv)
    try:
        root = canonical_root(args.project)
        if args.command == "apply":
            result = apply(root, load_candidate(args.candidate))
        elif args.command == "recall":
            if not 1 <= args.limit <= 100:
                raise KnowledgeError("limit 须为 1 至 100")
            result = recall(root, args.topic, args.limit)
        elif args.command == "index":
            result = {"path": rebuild(root)}
        elif args.command == "fingerprint":
            result = {"path": args.path, "sha256": fingerprint(root, args.path)}
        else:
            if args.reset or args.init:
                with locked(root):
                    result = identity(root, persist=True, reset=args.reset)
            else:
                result = identity(root)
                if read_file(root, OWNED_JSON[0]) is None and not git(root, "rev-parse", "--git-common-dir"):
                    result["project_id"] = None
            result["source_version"] = source_version(root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError) as error:
        print(redact(str(error)), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
