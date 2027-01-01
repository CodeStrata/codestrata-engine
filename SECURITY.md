# Security Policy

## Supported versions

| Version | Supported |
| ------- | --------- |
| 0.5.x   | Yes |
| 0.4.x and older | No. Please upgrade to 0.5 |

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities, and
**do not disclose publicly** before coordinated release of a fix or advisory.

Report privately via:

* A private **GitHub Security Advisory** on the affected public repository
  (preferred when enabled), or
* The security contact listed on the repository’s GitHub profile / security
  policy page (no personal emails are published in this file)

Include:

* A description of the issue and its impact
* Steps to reproduce (proof of concept if available)
* Affected versions or commit SHAs if known
* Whether you plan coordinated disclosure timing preferences

You should receive an acknowledgment within **7 days**. We aim to provide a fix
or mitigation timeline within **30 days** for confirmed issues in supported
versions, then coordinate disclosure with you.

## What CodeStrata does with a repository

* It never runs, imports or installs the code that it reads.
* It uses no network, and no command calls an AI service.
* It masks credentials of well-known formats in its reports and answers. It cannot know every format, so look at a report
  before you share it. Only `--write-secrets` writes what it found unmasked, to `.codestrata/SECRETS.local.md`, which Git
  ignores.
* The settings of a repository belong to its owner. For a repository that you do not trust, use `--no-config`.
* No text in a change, a comment or a description switches a check off. Only an approved entry in
  `.codestrata/exceptions.yaml` can, and it expires. `pr-check` uses the file from before the change. See
  [Check a change](docs/pr-check.md#what-a-change-cannot-do).
* The MCP tools can only propose an exception, and `codestrata exception approve` asks a person at a terminal. Neither can
  stop someone who edits the file by hand, so review `.codestrata/exceptions.yaml` like code, for example with `CODEOWNERS`.

Please report it if CodeStrata does not behave like this.
