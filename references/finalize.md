# Pause, close, or retire a project

Run this only for an explicit project-level request. Resolve its root, scope,
and actual source version. Consult the relevant iContext notes, project docs
and optional iCode evidence. Verify source facts and existing links.

- `pause` saves a checkpoint with current state, outstanding work, and a
  recovery entry. Use the handoff requirements with a project-level title.
- `close` describes purpose, source and architecture, build/run/deploy,
  dependencies, key decisions and evidence, open issues, actual verification
  and missing coverage, iCode references, and recovery steps. Cite maintained
  documentation. Supply the final Markdown and its matching SHA256 (or null
  on first write) in the [writer candidate format](writing.md), using the
  path `.ai/icontext/archive/PROJECT_FINAL.md`. Check the generated manifest
  and report missing areas.
- `retire` first assesses necessary source, local refs and changes,
  subrepositories, LFS, dependencies, environment, and all unique files.
  Back up only the authorized scope outside the project, and test recovery
  in a separate directory. Report whether the evidence supports readiness
  and name everything still missing. See the README for executable modes.
  If the final document describes a different source baseline or lacks a
  verifiable baseline, review the new source and refresh it with `close`.

Invoke the management CLI with its `--help` for exact arguments. When the user
explicitly authorizes an iCode operation, load the actual installed iCode Skill
and run its project-specific `doc` or `bak` entry. Confirm the result against
the selected project. Supply one result for each authorized operation to
`finalize --icode-results <results.json>` after the invocation returns.

```json
[
  {"operation": "doc", "status": "completed", "artifact_path": "/absolute/path/to/project_docs/project/main"},
  {"operation": "bak", "status": "failed", "reason": "The iCode command did not produce a snapshot"}
]
```

The CLI reads the files back, records verified paths and hashes, and retains
failed or unverified results. Report a missing Skill or failed invocation
using `failed` with a concise sanitized reason. Cite verified artifacts in
the final record. Keep iCode ticket backups alongside the separate source and
project knowledge backup. Project and session deletion remain manual decisions.
