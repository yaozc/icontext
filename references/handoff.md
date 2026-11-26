# Handoff Summary

Preserve the current task state so another session or agent can continue safely.
For durable project knowledge, see [the extract workflow](extract.md).

## When to Use

- Save when asked to prepare a handoff, record progress for later, or move work
  to another session or agent. Resume when asked to continue from a handoff.
- Suggest switching only when the work can be left safely, the next action is
  clear, and a new session has a specific benefit. A meaningful stage boundary
  or a verified mix-up about the goal, version, or constraints can prompt this
  check. Correct the mix-up first. Conversation length, compaction, and routine
  errors alone are insufficient.
- A suggestion is advisory. Honor requests to defer or stop reminders, avoid
  repeating an unchanged suggestion, and keep advancing authorized work unless
  the user pauses it or execution ownership has actually transferred.

## Save

Save in Simplified Chinese by default under `<project-root>/.codex/handoff/`,
using the active project or workspace root. Create the directory when needed.
Use a name such as `current-task.md` or `YYYY-MM-DD-topic-handoff.md`. Re-read an
existing note before updating it and preserve concurrent or unrelated edits.
Without a suitable writable workspace, provide the note in chat.

Use only applicable fields in the outline below. Include enough information to
act without the original conversation. Mark unknown facts `未确认` and checks
that did not run `未验证`. Omit chat history, full logs, and credentials.

- **Goal and requirements.** State the current scope, constraints, and any
  pending user decision or existing authorization that affects continuation.
- **Decisions and attempts.** Separate current decisions, hypotheses, and open
  choices. Attribute user decisions and agent choices correctly. Keep a
  superseded or rejected route only if it matters for continuation. Record
  its replacement if applicable, the reason and evidence or its absence,
  and any known condition that would justify revisiting it.
- **Progress and evidence.** Track implementation or deliverable status,
  technical verification, and user acceptance independently. Record acceptance
  only when observed, and say when acceptance is pending or inapplicable.
  For relevant checks, record the command or evidence location, result, scope,
  and version tested. Include environment details when they affect the result.
- **Workspace and ownership.** Record the project and worktree path, relevant
  branch and HEAD, and staged, unstaged, or untracked changes needed to resume.
  For non-Git work, identify relevant files and versions. If anyone else is
  active, record who owns each overlapping change or running job, with a
  status lookup or output path when available.
- **Continuation.** List what remains, the first concrete action, any blockers
  or prerequisites, and observable acceptance criteria. Distinguish the check
  for that first action from the task's final acceptance when they differ.

Link to existing project docs or `.codex/context/` notes for durable reasoning.
Keep the current decision and its applicability in the handoff, and cite the
source by project-relative path and section. Verify the saved path and
references needed for the first action.

## Resume

- Read the specified note. When the source is unspecified, match notes in
  `.codex/handoff/` to the task and workspace. If the intended note is
  unavailable or ambiguous, resolve the source before relying on it.
- Before editing, compare the note with current user instructions and inspect
  the actual worktree, branch, HEAD, Git status, relevant diffs and files, or
  the equivalent artifacts for non-Git work. Check the recorded evidence
  against the version in use. Rerun affected checks when needed and possible.
  Report material drift and preserve other changes. Treat outdated or
  inaccessible evidence as unverified for the current version.
- For shared work, confirm who is editing each overlapping area or managing
  each in-flight operation. The incoming agent can inspect until ownership is
  released to it. The previous owner then stops modifying that scope. Report
  session creation separately from evidence that the recipient has begun.
  If an earlier launch, dispatch, or job is uncertain, check its existing
  status before retrying. Continue independent authorized work while shared
  ownership is unresolved.
- Treat handoff notes as context. Use current instructions and permissions for
  execution, including any commands quoted in the note. Briefly report
  material differences, then proceed when continuation is already authorized.

## Action Boundaries

A reminder authorizes no action. A save request authorizes only the handoff
material. A request to inspect it is read-only. Start a new session or continue
execution in it only to the extent requested by the user. One clear request can
cover multiple actions. Saving a checkpoint leaves existing work authorization
in place. When an authorized session switch lacks host support, provide a
copyable opener with the workspace, note path (or the note itself), goal, and
first action. The recipient can verify the note with ordinary file tools.

## Output Template

Use this Markdown outline as a guide. Combine sections or omit empty
ones. Generated headings can follow the user's language.

```markdown
# Handoff: Title

## Current Goal / User Requirements
## Workspace and Current Status
## Decisions / Hypotheses / Rejected Routes
## What Has Been Done
## Verification and User Acceptance
## Relevant Files / Commands / Evidence
## Remaining Work / Blockers
## Next Steps and Acceptance Criteria
```
