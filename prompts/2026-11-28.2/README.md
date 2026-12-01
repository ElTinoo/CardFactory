# Prompt 2026-11-28.2

Base prompt of the generation, one file per part. `$name` placeholders are filled by the server
(`$$` writes a dollar sign). The system prompt is assembled as: the stage's task (`task-*.md`), `common.md`,
the profile's instructions (`instructions.md`) and examples (`examples.md`) when it has some, then `closing.md`,
separated by blank lines. This file is documentation only.

To try a change: copy this folder under a new name (the version), edit, and compare it blind with the
current one in the Laboratory. Never edit a version already used for real cards: its jobs record the version.
