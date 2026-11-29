---
title: Maintaining these docs
tags: [meta]
updated: 2026-11-30
---

# Maintaining these docs

**Rule: a change to the code updates the matching page in the same commit.** A pull request that changes
behaviour described here without touching the page is incomplete.

## Conventions
- **One page per module or concern**, named after it. Each page starts with YAML front matter:
  ```yaml
  ---
  title: Job queue
  tags: [server, queue]
  sources: [server/app/queue.py]   # files the page describes, relative to the repository root
  updated: 2026-11-30              # date of the last content change
  ---
  ```
  `sources` tells which pages to revisit when a file changes:
  `grep -rl "server/app/queue.py" docs/technical`.
- **Links are relative Markdown links** (`[Job queue](../server/job-queue.md)`), not `[[wikilinks]]`, so they
  work on GitHub too. In Obsidian: *Settings → Files and links → Use [[Wikilinks]]* off, and
  *New link format* "Relative path to file".
- **Diagrams in Mermaid** (rendered by Obsidian and GitHub).
- **Describe, don't duplicate**: name functions and constants, give the rules and their reasons, link the
  source. No large code copies, which go stale.
- **English**, like the rest of the repository. UI strings quoted as they appear (French for now).
- Design decisions and measurements belong in [`../design.md`](../design.md); link to it rather than repeating it.
- The `.obsidian/` folder (your local workspace settings) is ignored by Git.

## When to touch what
| Change | Pages |
|---|---|
| New or changed environment variable | [Configuration](server/configuration.md), `.env.example` |
| New migration | [Database](server/database.md) |
| New or changed route | [HTTP API](server/http-api.md), and the page of its module |
| Status added or transition changed | [Life cycles](overview/lifecycles.md) |
| Prompt or validation rule | [Generation](server/generation.md) (and bump `PROMPT_VERSION`) |
| New CLI command | [CLI](server/cli.md) |
| New test marker or fixture | [Testing](testing.md) |
| Dockerfile or Compose | [Image and Compose](deployment/image-and-compose.md) |
