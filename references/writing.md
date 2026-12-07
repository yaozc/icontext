# Write knowledge safely

Use the absolute path of `tools/knowledge_writer.py` from the loaded Skill
directory. Resolve the actual project root and check the target before
writing. For each document supply one object in a JSON list.

```json
[
  {
    "path": ".ai/context/session-identity.md",
    "markdown": "# Session identity\n\nRecord the confirmed behavior and its evidence.",
    "expected_sha256": null,
    "title": "Session identity",
    "summary": "The source identity used by session processing",
    "tags": ["session"],
    "scope": "project",
    "source_agent": "codex-cli"
  }
]
```

```bash
python3 <skill-root>/tools/knowledge_writer.py --project <root> fingerprint .ai/context/session-identity.md
python3 <skill-root>/tools/knowledge_writer.py --project <root> apply <candidate.json>
```

Use `null` for a new path. To update a note, use the exact current SHA256,
preserve applicable user edits, and merge relevant content. On conflict,
re-read and merge the current notes before retrying. Handoff uses checkout
scope. Use project or branch scope for durable knowledge only if evidence
supports it. Use the actual source Agent name, or `unknown` when unavailable.
Keep candidate files temporary and free of credentials and raw transcripts.
Older Markdown remains readable. When Python or a writable project is
unavailable, report the limitation. Write manual Markdown to the usual
path when authorized and writable, or return Markdown in chat. Manual
fallback cannot participate in the writer lock.
