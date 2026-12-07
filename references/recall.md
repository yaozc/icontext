# Recall project knowledge

Use the active project root or an explicitly chosen root. Search for task terms,
symptoms, file paths, and decision topics. Run the search with the actual
installed Skill path and the project root.

```bash
python3 <skill-root>/tools/knowledge_writer.py --project <root> recall "<topic>"
```

Load only the relevant Markdown passages and cross-check the evidence against
the working tree, version, and runtime. Use the result's `source_version` and
`applicability` fields to interpret the candidate. A matching snapshot appears
as `review`. A different revision or working tree is useful as historical
reference and needs a current verification. Treat `unknown_version`, including
legacy Markdown, as evidence with an unconfirmed source version.

`conflicts_with` points to other context notes with different content under the
same normalized title, relative directory, and scope. Disjoint tags separate
topics when both notes have tags. Read the related passages before declaring
that one finding supersedes another. The generated index is a
navigation aid. Use direct search when the helper or index is unavailable.
Search `.ai/context/` first, then relevant `.ai/handoff/`, old
`.codex/context/` and `.codex/handoff/`, and project documentation.
Use iCode candidates only after checking ticket scope, source version,
delivery verdict, and verification evidence. If available, use the optional
iCode query from the README. Return concise project-relative source references.
