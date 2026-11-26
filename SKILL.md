---
name: icontext
description: Quick commands for icontext handoff (save a handoff), icontext resume (continue from a handoff), and icontext extract (save durable project knowledge). Use when the user invokes icontext or asks for its commands.
---

# icontext

Read the subcommand after `icontext`. Support the host's skill invocation
prefix (`$` or `/`, where available) and plain-language invocation.

| Subcommand | Read | Action |
| --- | --- | --- |
| `handoff` | [Handoff](references/handoff.md#save) | Save a handoff for the active task. |
| `resume [path]` | [Handoff](references/handoff.md#resume) | Verify the named or matching handoff, then continue in this session within the user's authorization. |
| `extract [topic]` | [Extract](references/extract.md) | Extract durable knowledge from the conversation, optionally scoped to a topic. |

Load only the selected reference from this directory. Use the complete
handoff reference for its shared rules and the section selected by the command.
Apply the workflow in the current conversation with the user's path, topic, and
constraints. References to the other workflow describe when it applies.

With no subcommand, use an unambiguous action stated in the same request.
If the action is unclear or the subcommand is unknown, just show the three
commands. Follow the selected workflow's defaults and permission boundaries.
