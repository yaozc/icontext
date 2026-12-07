---
name: icontext
description: Save a handoff, resume work, extract or recall project knowledge, archive a task, or record a project pause, close, or retirement when the user invokes icontext or asks for its commands. Also use to assess a handoff during a long task when an independently verifiable stage ends, a confirmed mix-up about the goal, version, or constraints has been corrected, or a user-specified checkpoint is reached.
---

# icontext

## Assess a Handoff

During an active long task, assess whether to suggest a handoff when an
independently verifiable stage ends and work remains, after correcting a confirmed
mix-up about the goal, version, or constraints, or at a user-specified checkpoint.
Read the [handoff reminder rules](references/handoff.md#handoff-reminders) to
decide whether to mention it in a normal progress update.

## Commands

Read the subcommand after `icontext`. Support the host's skill invocation
prefix (`$` or `/`, where available) and plain-language invocation.

| Subcommand | Read | Action |
| --- | --- | --- |
| `handoff` | [Handoff](references/handoff.md#save) | Save a handoff for the active task. |
| `resume [path]` | [Handoff](references/handoff.md#resume) | Verify the named or matching handoff, then continue in this session within the user's authorization. |
| `extract [topic]` | [Extract](references/extract.md) | Extract durable knowledge from the conversation, optionally scoped to a topic. |
| `recall [topic]` | [Recall](references/recall.md) | Find relevant saved evidence and check its applicability. |
| `archive` | [Archive](references/archive.md) | Preserve the handoff and durable findings appropriate to each task. |
| `finalize --mode pause/close/retire [path]` | [Finalize](references/finalize.md) | Record explicit project lifecycle decisions. |

Load only the selected reference from this directory. Use the complete
handoff reference for its shared rules and the section selected by the command.
Apply the workflow in the current conversation with the user's path, topic, and
constraints. References to the other workflow describe when it applies.

With no subcommand, use an unambiguous action stated in the same request.
If the action is unclear or the subcommand is unknown, show the six
commands. Follow the selected workflow's defaults and permission boundaries.
