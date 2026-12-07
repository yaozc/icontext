"""人工归档和后台归档共用的任务分流。"""

import re

from knowledge_writer import Conflict, KnowledgeError, apply, digest, note_path, read_file, redact, validate_document


STATES = ("completed", "incomplete", "uncertain")
MAX_TASKS = 20

DOCUMENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "path": {"type": "string"}, "markdown": {"type": "string"},
        "expected_sha256": {"type": ["string", "null"]},
        "title": {"type": "string"}, "summary": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "scope": {"type": "string", "enum": ["project", "branch", "checkout"]},
        "source_agent": {"type": "string"},
    },
}
DOCUMENT_SCHEMA["required"] = list(DOCUMENT_SCHEMA["properties"])
REFERENCE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["path", "sha256"],
    "properties": {"path": {"type": "string"}, "sha256": {"type": "string"}},
}
TASK_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "title": {"type": "string"}, "state": {"type": "string", "enum": list(STATES)},
        "valuable": {"type": "boolean"},
        "documents": {"type": "array", "items": DOCUMENT_SCHEMA},
        "reused": {"type": "array", "items": REFERENCE_SCHEMA},
    },
}
TASK_SCHEMA["required"] = list(TASK_SCHEMA["properties"])
ARCHIVE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["tasks"],
    "properties": {"tasks": {"type": "array", "items": TASK_SCHEMA}},
}
ICODE_ARTIFACT = re.compile(r"\.icode_output/\.icode_output_[0-9]+/[^./][^/]*\.md\Z")


def archive(root, candidate, *, source=None, observed_version=None, expected_checkout=None, stage=None):
    if not isinstance(candidate, dict) or set(candidate) != {"tasks"}:
        raise KnowledgeError("归档候选必须包含 tasks")
    tasks = candidate["tasks"]
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= MAX_TASKS:
        raise KnowledgeError("tasks 须为非空列表，且至多 20 项")
    staged = []
    results = []
    for task in tasks:
        if not isinstance(task, dict) or set(task) != set(TASK_SCHEMA["required"]):
            raise KnowledgeError("归档任务字段不符合协议")
        state, title, valuable = task["state"], task["title"], task["valuable"]
        documents, reused = task["documents"], task["reused"]
        if (
            state not in STATES or not isinstance(title, str) or not title.strip() or len(title) > 200
            or not isinstance(valuable, bool) or not isinstance(documents, list)
            or not isinstance(reused, list) or len(reused) > 20
        ):
            raise KnowledgeError("归档任务字段无效")
        kinds = set()
        task["title"] = redact(title)
        for document in documents:
            validate_document(document)
            if source:
                document["source_agent"] = source
            for key in ("markdown", "title", "summary", "source_agent"):
                document[key] = redact(document[key])
            document["tags"] = [redact(tag) for tag in document["tags"]]
            kinds.add(note_path(document["path"])[1])
        verified = []
        for reference in reused:
            if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
                raise KnowledgeError("复用引用字段无效")
            relative = reference["path"]
            if not isinstance(relative, str) or not ICODE_ARTIFACT.fullmatch(relative):
                note_path(relative, legacy=True)
            if redact(relative) != relative:
                raise KnowledgeError("复用路径疑似含凭据")
            raw = read_file(root, relative)
            if raw is None or digest(raw) != reference["sha256"]:
                raise Conflict(f"{relative}: 复用来源已变化或缺失")
            verified.append(reference)
        if not valuable and (documents or reused):
            raise KnowledgeError("无工程价值的任务不应提供产物")
        if valuable:
            if state == "completed" and ("handoff" in kinds or not (documents or reused)):
                raise KnowledgeError("已完成且有价值的任务须提供长期知识或有效的复用来源")
            if state != "completed" and "handoff" not in kinds:
                raise KnowledgeError("仍需跟进的任务须提供交接")
        staged.extend(documents)
        results.append({"state": state, "paths": [doc["path"] for doc in documents], "reused": verified})
    if stage:
        stage(candidate)
    written = {entry["path"]: entry for entry in apply(
        root, staged, observed_version=observed_version, expected_checkout=expected_checkout
    )}
    for item in results:
        item["outputs"] = [written[path] for path in item.pop("paths")]
    state = next((value for value in ("incomplete", "uncertain", "completed")
                  if any(item["state"] == value for item in results)), "uncertain")
    return {
        "archive_status": "completed" if any(entry["changed"] for entry in written.values()) else "skipped",
        "task_state": state, "tasks": results,
    }
