# Security policy

CardFactory handles your documents, an Anki collection and secrets (UI password, worker token, sync account).

## Reporting a vulnerability
Please **do not open a public issue**. Use GitHub's private vulnerability reporting
(*Security → Report a vulnerability* on the repository). You should get an answer within a week.

Please include the version (or commit), the affected component (server, worker, image), and steps to reproduce.

## Supported versions
Only the latest release receives fixes.

## Scope notes
- The app is designed for a single trusted user behind HTTPS, ideally on a private network or a VPN.
- Card text produced by the LLM is treated as untrusted (strict CSP, text-only rendering, HTML escaping for Anki).
- Uploaded PDFs are parsed in a child process with memory and time limits.
