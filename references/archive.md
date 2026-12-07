# Archive a task or session

Use the current Agent context for manual archive. Match the project and
checkout, then evaluate each task. Use actual implementation, technical
verification, and user acceptance as separate facts.

- For completed work, extract confirmed durable knowledge or cite the existing
  source that covers it. Skip temporary consultations and work with no future value.
- For incomplete work, record a handoff and preserve any separate settled finding.
- For uncertain work with engineering value, record the open question, evidence
  and first next action as a handoff. Keep any stable finding separate.
- Compare related iCode tickets and project documents per task. Reuse confirmed
  coverage and preserve the missing details. Include durable source references
  in the body of a new note when those sources are outside the iContext directories.

Follow the handoff and extraction content rules. Pass a JSON object
`{"tasks":[...]}` to `archive_cli.py archive`, using the writer protocol in
[writing](writing.md). Each task carries `title`, `state` (`completed`,
`incomplete`, or `uncertain`), `valuable`, `documents`, and `reused`.
The latter is a list of verified `{"path", "sha256"}` references to current or
legacy iContext Markdown or a project-local formal iCode ticket Markdown
artifact whose content and scope were checked. Use empty lists when there is
no value to persist.
If optional external sources fully cover the useful result, report those
sources and skip additional writing. Review the returned paths and hashes.
Use current project permissions. The host conversation remains untouched.
