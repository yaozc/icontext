"""用实际安装的 iCode 只读接口查找本工程相关资料。"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys

from knowledge_writer import KnowledgeError, git, read_file, redact


TICKET = re.compile(r"\.icode_output_[0-9]+\Z")
CONTROL_FILES = (".ico_metadata.json", ".ico_events.jsonl", ".icontrol_txn.json", ".ico_storage")
READER = """
import json
from pathlib import Path
import sys
tools, ticket = sys.argv[1:]
sys.path.insert(0, tools)
from icode_control import read_metadata_readonly
try:
    print(json.dumps(read_metadata_readonly(Path(ticket)), ensure_ascii=False))
except Exception:
    sys.exit(2)
"""


def under(path, root):
    path = Path(path).expanduser()
    candidate = path.resolve()
    if candidate != path or root not in candidate.parents:
        return None
    return candidate


def read_json(path, root):
    if not path.is_absolute() or under(path, root) is None:
        return None
    try:
        raw = read_file(root, path.relative_to(root).as_posix())
        return json.loads(raw) if raw else None
    except (OSError, ValueError):
        return None


def installed_tools(skill_root):
    candidates = [skill_root] if skill_root is not None else [
        Path("~/.agents/skills/icode").expanduser(), Path("~/.codex/skills/icode").expanduser(),
        Path("~/.claude/skills/icode").expanduser(),
    ]
    for path in candidates:
        root = Path(path).expanduser().resolve()
        tools = root / "tools"
        if tools.is_dir() and (tools / "icode_control.py").is_file():
            return tools
    return None


def read_ticket(tools, ticket):
    if any((ticket / name).is_symlink() for name in CONTROL_FILES):
        return None
    if any(item.is_symlink() for item in (ticket / ".ico_storage").rglob("*")):
        return None
    try:
        process = subprocess.run(
            [sys.executable, "-I", "-B", "-S", "-c", READER, str(tools), str(ticket)],
            cwd=tools, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONIOENCODING": "utf-8"},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12, check=True,
        )
        if len(process.stdout) < 2 * 1024 * 1024:
            value = json.loads(process.stdout)
            if isinstance(value, dict) and isinstance(value.get("ticket_id"), str) and value["ticket_id"]:
                return value
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def text_field(value, limit=300):
    return redact(" ".join(value.split())[:limit]) if isinstance(value, str) else ""


def match(query, *values):
    if not query:
        return True
    haystack = " ".join(text_field(value, 1000) for value in values).casefold()
    return query in haystack or any(word in haystack for word in query.split())


def worktree_for(value, project):
    if not isinstance(value, str) or not Path(value).is_absolute():
        return False
    return Path(value).resolve() == project


def discover(project, *, skill_root=None, data_root=None, topic=""):
    project = Path(project).resolve(strict=True)
    data = Path(data_root or "~/.claude/icode_data").expanduser().resolve()
    tools = installed_tools(skill_root)
    query = topic.casefold().strip()
    evidence, diagnostics = [], []
    tickets_root = project / ".icode_output"
    tickets = {}
    if not tickets_root.is_symlink():
        for path in sorted(tickets_root.glob(".icode_output_*"))[:100]:
            if path.is_dir() and not path.is_symlink() and TICKET.fullmatch(path.name):
                tickets[path] = None

    index = read_json(data / "index.json", data) if data.is_dir() else None
    if isinstance(index, dict):
        rows = index.get("tickets", [])
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not worktree_for(row.get("project_path"), project):
                continue
            ticket_id = row.get("ticket_id")
            if not isinstance(ticket_id, str) or not ticket_id.strip():
                continue
            for field in ("archive_path", "backup_path"):
                value = row.get(field)
                candidate = under(value, data) if isinstance(value, str) else None
                if candidate is not None and candidate.is_dir() and TICKET.fullmatch(candidate.name):
                    tickets.setdefault(candidate, ticket_id)
    if tools is None and tickets:
        diagnostics.append({"code": "icode_reader_missing"})
    seen = set()
    if tools:
        for path, expected in list(tickets.items())[:150]:
            logical = read_ticket(tools, path)
            owner = logical.get("project_path") if logical is not None else None
            if (
                logical is None or (expected is not None and expected != logical["ticket_id"])
                or (owner is not None and not worktree_for(owner, project))
            ):
                diagnostics.append({"code": "icode_coverage_unconfirmed", "path": str(path)})
                continue
            ticket_id = logical["ticket_id"]
            title = text_field(logical.get("requirement_summary")) or text_field(logical.get("requirement"))
            if ticket_id in seen or not match(query, title, ticket_id, path.name, str(logical.get("keywords", []))):
                continue
            seen.add(ticket_id)
            artifacts = [str(item) for item in sorted(path.glob("*.md")) if item.is_file() and not item.is_symlink()][:12]
            verification = logical.get("verification_runs", [])
            evidence.append({
                "kind": "ticket", "path": str(path), "ticket_id": ticket_id, "title": title,
                "ownership_confirmed": owner is not None or expected is not None,
                "status": text_field(logical.get("status")), "delivery_verdict": text_field(logical.get("delivery_verdict")),
                "artifacts": artifacts, "verification_runs": [
                    {key: text_field(item[key], 120) for key in ("status", "outcome", "phase", "result")
                     if isinstance(item.get(key), str)}
                    for item in verification[:25] if isinstance(item, dict)
                ] if isinstance(verification, list) else [],
            })
    if data.is_dir():
        branch_value = git(project, "rev-parse", "--abbrev-ref", "HEAD")
        branch = branch_value.decode().strip() if branch_value else None
        head_value = git(project, "rev-parse", "HEAD")
        head = head_value.decode().strip() if head_value else None
        for metadata_file in sorted((data / "project_docs").glob("*/*/_meta.json"))[:250]:
            metadata = read_json(metadata_file, data)
            if not isinstance(metadata, dict) or not worktree_for(metadata.get("git_root"), project):
                continue
            recorded_branch, recorded_head = metadata.get("branch"), metadata.get("head_commit")
            if branch == "HEAD" and recorded_head != head:
                continue
            if branch not in ("HEAD", None) and recorded_branch != branch:
                continue
            applicability = "review" if head and recorded_head == head else "source_version_unconfirmed"
            paths = list(metadata_file.parent.glob("*.md"))
            dependencies = metadata.get("module_deps", [])
            if isinstance(dependencies, dict):
                dependencies = list(dependencies.values())
            if isinstance(dependencies, list):
                for dependency in dependencies[:30]:
                    path = dependency.get("doc_path") if isinstance(dependency, dict) else None
                    if not isinstance(path, str):
                        continue
                    snapshot = Path(path)
                    if not snapshot.is_absolute():
                        snapshot = data / snapshot
                    if under(snapshot, data) and "module_docs" in snapshot.parts and snapshot.is_dir():
                        paths.extend(snapshot.glob("*.md"))
            for path in sorted(set(paths)):
                if under(path, data) is None:
                    continue
                try:
                    raw = read_file(data, path.relative_to(data).as_posix())
                    if not raw:
                        continue
                    content = raw[:4096].decode("utf-8", "ignore")
                except (OSError, KnowledgeError):
                    continue
                title = next((text_field(line[2:]) for line in content.splitlines() if line.startswith("# ")), path.stem)
                if match(query, title, path.name, content[:1000]):
                    evidence.append({"kind": "knowledge", "path": str(path), "title": title,
                                     "branch": recorded_branch, "source_version": recorded_head,
                                     "applicability": applicability})
                if len(evidence) >= 40:
                    break
            if len(evidence) >= 40:
                break
    return {"evidence": evidence[:40], "diagnostics": diagnostics[:40]}
