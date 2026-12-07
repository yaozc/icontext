# Extract Context

Turn a long conversation into reusable, verifiable, searchable project
knowledge instead of a chat summary.

## When to Use

Use this skill when:

- The user explicitly wants to save or archive engineering knowledge from a
  conversation
- A debugging, incident, or implementation discussion has reached a stable
  conclusion
- The conversation contains reusable constraints, decisions, commands, or
  verification steps for future team members

Do not use this skill when:

- The conversation is still exploratory and has not reached a stable
  conclusion
- The content is mainly temporary task state, short-term handoff notes, or an
  unfinished investigation; see [the handoff workflow](handoff.md)
- There is no reusable engineering knowledge, only general discussion

## Output Decision

Before writing anything, confirm that the conversation contains at least one
of the following:

- A confirmed or high-confidence root cause
- A stable implementation decision
- A reusable debugging pattern
- A verified command sequence
- A project-specific constraint worth preserving

If none of these exist, do not force a document. Clearly state that there is
not enough durable project knowledge to preserve.

## Output Location

Always write generated documents under the active project or workspace root.
Never save extracted knowledge inside the global skill directory.

Write to:

```text
<project-root>/.ai/context/
```

The `.ai/` directory is host-neutral, so extracted knowledge is shared across
Codex, Claude Code, and other agent hosts working in the same project.

If the target directories do not exist, create them inside the current
project before writing the document.

Good candidates for `<project-root>/.ai/context/`:

- Conclusions about long-term project behavior
- Module constraints, decisions, root causes, and risks
- Reusable verification methods
- Project-specific engineering rules or patterns

## Extraction Rules

- Use Simplified Chinese by default for generated documents unless the user
  asks for another language
- Keep only confirmed, reusable, future-useful information
- Preserve current conclusions with their evidence and applicability. Label
  any superseded decision that still matters and point to its replacement.
- Do not preserve prompt wording, chat tone, or role-based phrasing
- The document must be readable without the original conversation
- Do not write a transcript-like narrative of who said what
- Mark uncertain items explicitly as `未确认`
- Only include commands that were verified or are necessary for reproduction
  or verification
- Keep a rejected approach only if it prevents a recurring mistake. Explain
  why it failed or was ruled out, link the evidence, and note any known limits
  on the conclusion.
- List only genuinely relevant files that support the conclusion

## Relationship to Handoffs

Keep stable conclusions and reusable checks here. Put live task status,
pending acceptance, and the next action in the handoff notes.
If reading a handoff for evidence, verify any conclusion against primary
sources before promoting it. Add a project-relative link to the handoff only
if it helps locate evidence. Update an existing durable note on the same
topic or link to the maintained project source if it already covers the
conclusion. Produce each document only when its own use case applies.

## Filename Rules

- Use lowercase kebab-case
- Try to include both the topic and the conclusion type
- Prefer these patterns for durable knowledge:
  - `topic-decision.md`
  - `module-root-cause.md`
If the user does not provide a filename, suggest one based on the topic.

## Writing Steps

1. Resolve the active project or workspace root
2. Check whether durable knowledge actually exists
3. Collect only final confirmed information and necessary evidence
4. Create the target directory under the current project if needed
5. Write using the template and the [knowledge writer protocol](writing.md).
   If Python is unavailable, save Markdown under the same location and report
   that the unified write checks did not run.
6. Mark all uncertain items as `未确认`
7. If no durable knowledge exists, stop and say so instead of generating a
   document

## Output Template

````markdown
# Title

## Problem

Describe the actual issue or topic.

## Context

Important background, environment, constraints, and project details.

## Scope

State which modules, platforms, or environments this applies to. If unknown,
write `未确认`.

## Root Cause

Write the confirmed root cause. If it is not confirmed, write `未确认` and
briefly state the strongest current evidence.

## Decision

What was decided, and why.

## Solution

Describe the established solution and where it applies.

## Tradeoffs

Preserve only alternatives that inform future decisions, with their reason,
evidence, and scope.

## Verification

Describe a reproducible check, its scope, and any evidence from actual runs.

## Risks

Remaining risks, edge cases, or things to watch.

## Related Files

- `path/to/file.dart` - why it matters
- `path/to/file.md` - why it matters

## Commands

```bash
command here
```

## Long-Term Follow-up (Optional)

Record only follow-ups with lasting relevance. Link to the active task for
its execution status.
````

## Quality Bar

The final document should:

- Be directly readable and reusable by future team members
- Stand on its own without the original conversation
- Emphasize conclusions, constraints, verification, and risks instead of the
  discussion history
- Stay concise, engineering-focused, and free of filler
