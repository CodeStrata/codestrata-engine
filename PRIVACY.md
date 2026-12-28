# Privacy (CodeStrata Engine)

This page is about the command line from 0.4.0 on. The page for all CodeStrata products is
https://docs.codestrata.ai/security/privacy.

- **Your source code stays on your computer.** No command uses the network, an account or an API key.
- **There is no telemetry.** The engine sends nothing about you, your code or your use. There is no setting for it,
  because there is nothing to switch off.
- **No AI service is called.**
- **Nothing is published.** The reports are files on your disk, in `.codestrata/reports` or the folder that you name. Who
  gets them is up to you.
- **Credentials of well-known formats are masked** in the reports, the comments and the answers to coding agents. The unmasked values are
  written only with `--write-secrets`, to `.codestrata/SECRETS.local.md`, which Git ignores.

The reports hold the names of files and functions, findings, how often files changed in the history of Git, and who
approved an exception and why. Look at them before you share a report about private code.

`codestrata mcp` answers the coding agent that started it. What that agent sends to its own provider is decided by the agent.

Versions up to 0.3.1 have optional telemetry, which is off by default. The documentation of v0.3.1 describes it.

Report privacy concerns privately, as [SECURITY.md](SECURITY.md) describes.
