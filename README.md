# CodeStrata Engine (Community Edition)

**Engineering decisions grounded in code.**

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/License-AGPL--3.0--or--later-blue.svg)](#dual-licensing)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![Edition: Community](https://img.shields.io/badge/edition-Community-brightgreen.svg)](#how-codestrata-fits-together)
[![PyPI](https://img.shields.io/pypi/v/codestrata?label=PyPI&color=blue)](https://pypi.org/project/codestrata/)
[![Install CodeStrata for VS Code](https://img.shields.io/badge/Install-CodeStrata%20for%20VS%20Code-007ACC?logo=visualstudiocode&logoColor=white)](https://marketplace.visualstudio.com/items?itemName=CodeStrataAI.codestrata-assessment)
[![Try online](https://img.shields.io/badge/Try%20online-codestrata.ai%2Ftry-0b3f3f)](https://codestrata.ai/try/)

CodeStrata reads a repository and shows where its risk is: code health, hotspots in the history of Git, findings with
their evidence, and an interactive map. It also checks pull requests and answers coding agents.

- **Nothing leaves your computer.** It needs no account, API key, configuration or network, and it has no telemetry.
- **The same code gives the same result.** The results come from fixed rules. No command uses AI.
- **It says what it does not know.** A file that could not be read or a rule that had nothing to look at is reported, and
  never counts as clean.
- **It never runs the code that it reads.**

To see it without installing anything, [scan a public GitHub repository online](https://codestrata.ai/try/). That scan
runs on the servers of CodeStrata, not on your computer.

## Why CodeStrata?

| You | Your question | What you get |
| --- | ------------- | ------------ |
| **Write code** | Does my change make things worse, and what should I fix first? | `codestrata pr-check` before a commit or in CI, `codestrata next`, and answers for your coding agent over MCP |
| **Lead a team** | Where is the risk, and which files keep changing? | Code Health, the hotspots in the history of Git, and a map that you can open in a meeting |
| **Answer to auditors** | What does the code show, and who accepted the rest? | Findings that name NIST controls, and exceptions with an approver, a reason and a last day |

## Quick start

You need Python 3.12 or newer. Git is recommended: without the history there are no hotspots.

```bash
pip install codestrata
codestrata doctor
codestrata assess .
```

Then open `.codestrata/reports/report.html`. The other files next to it:

| File | What it is |
| ---- | ---------- |
| `report.html` | The report for people, in one file that also works offline |
| `TOPOLOGY.html` | The interactive map of the code |
| `assessment.json` | Everything in the report, for programs |
| `assessment.sarif` | The findings for GitHub code scanning and other tools |
| `topology.json` | The data of the map |

To try it on a sample, clone this repository and run `codestrata assess test-fixtures/sample-js-app`.

## Commands

| Command | What it does |
| ------- | ------------ |
| `codestrata assess` | Assesses a repository and writes the five files |
| `codestrata topology` | Writes only the map |
| `codestrata health` | Shows Code Health, the hotspots and dead code |
| `codestrata next` | Shows what to fix first |
| `codestrata pr-check` | Checks what is staged, a branch, a pull request or a diff file. `--format html` writes `pr-report.html`, a page to read and share |
| `codestrata exception` | Proposes, approves or checks exceptions. The approval asks a person at a terminal, and every exception expires |
| `codestrata mcp` | Answers coding agents over MCP. It needs `pip install 'codestrata[mcp]'` |
| `codestrata init`, `doctor`, `version` | Write the optional settings, check the setup, show the versions |

[docs/cli.md](https://github.com/CodeStrata/codestrata-engine/blob/main/docs/cli.md) has every option, the exit codes and the JSON for programs.

`codestrata assess --ingest-sarif FILE` adds the results of CodeQL, SonarQube, Semgrep, Snyk or Trivy to the report.

## Languages

| Area | Support |
| ---- | ------- |
| Code | JavaScript and TypeScript, Python, Java, C# and PHP |
| Licenses of installed packages (`--packages`) | Python, Java and .NET |

## Documentation

| Topic | Where |
| ----- | ----- |
| Install, first assessment, how to read the report and the map | [docs.codestrata.ai](https://docs.codestrata.ai) |
| Command line contract | [docs/cli.md](https://github.com/CodeStrata/codestrata-engine/blob/main/docs/cli.md) |
| Check a change, also in GitHub Actions with a [workflow to copy](https://github.com/CodeStrata/codestrata-engine/blob/main/examples/github-actions/pr-check.yml) | [docs/pr-check.md](https://github.com/CodeStrata/codestrata-engine/blob/main/docs/pr-check.md) |
| Coding agents (MCP) | [docs/mcp-for-agents.md](https://github.com/CodeStrata/codestrata-engine/blob/main/docs/mcp-for-agents.md) |
| What changed, and how to upgrade from 0.3 | [CHANGELOG.md](https://github.com/CodeStrata/codestrata-engine/blob/main/CHANGELOG.md) |
| Privacy | [PRIVACY.md](https://github.com/CodeStrata/codestrata-engine/blob/main/PRIVACY.md) |
| Help | [SUPPORT.md](https://github.com/CodeStrata/codestrata-engine/blob/main/SUPPORT.md) |
| Report a security problem | [SECURITY.md](https://github.com/CodeStrata/codestrata-engine/blob/main/SECURITY.md) |

## How CodeStrata fits together

| Part | What it does | How to get it |
| ---- | ------------ | ------------- |
| **CodeStrata Engine** (this repository) | The command line, the reports, the map, `pr-check` and the MCP server | Free under the AGPL, or with a [commercial license](#dual-licensing) |
| **[VS Code extension](https://marketplace.visualstudio.com/items?itemName=CodeStrataAI.codestrata-assessment)** | Shows in the editor what the engine found. It uses the command line, so install that first. This engine needs version 0.3.0 or newer of the extension | Visual Studio Marketplace |
| **[Try online](https://codestrata.ai/try/)** | Scans a public GitHub repository without an installation | Free for the Code Health & Architecture Map and the NIST AI RMF scan |
| **NIST evidence assessment** | Both scans, with a verdict per control and files for your auditor | With an access code, [ask@codestrata.ai](mailto:ask@codestrata.ai) |

## Evidence for NIST

Findings name the controls of NIST SSDF, the AI RMF and SP 800-53 that they are evidence against. CodeStrata collects
evidence from code. It does not certify compliance, and a person has to judge the controls.

## Contributing

See [CONTRIBUTING.md](https://github.com/CodeStrata/codestrata-engine/blob/main/CONTRIBUTING.md).

---

## Dual Licensing

CodeStrata Engine is available under **either** of two licenses:

1. **GNU AGPL-3.0-or-later**, free of charge, see [LICENSE](https://github.com/CodeStrata/codestrata-engine/blob/main/LICENSE).
2. **A commercial license**, for those who cannot or do not want to follow the AGPL.

> **Scanning your repository with CodeStrata does NOT make your code AGPL.** The license covers the code of CodeStrata,
> not the code that it reads.

| You want to | Under the AGPL |
| ----------- | -------------- |
| Run the engine on any code, private and commercial code included, on your computer or in CI | Yes. Your code keeps its license, and you owe nothing |
| Use, share or host the reports that it writes: `report.html`, `TOPOLOGY.html`, `assessment.json`, `assessment.sarif`, `topology.json` and `pr-report.html` of `pr-check --format html` | Yes, without publishing any source. Keep the notices of D3 and the fonts inside them |
| Change the engine for your own use inside your company | Yes. Nothing has to be published, and you can share the reports that it writes |
| Distribute the engine, changed or not, or let others use a changed engine over a network | Yes, if they can get the complete source under the AGPL |
| Ship the engine in a closed-source product, or offer a changed one as a service without its source | No. This needs the commercial license |

**Report Output Exception.** An additional permission under section 7 of the AGPL covers those six files, with
the page code of CodeStrata inside them. It does not cover the engine or the source of its map viewer: who changes
or hosts those follows the AGPL. Reports of an engine that you changed yourself are covered too, for example of one that
you only use inside your company. The exact terms are at the end of [LICENSE](https://github.com/CodeStrata/codestrata-engine/blob/main/LICENSE).

**Commercial license.** It is meant for enterprises whose policy rules out the AGPL, for vendors that build
the engine into their own product, and for buyers of a NIST evidence assessment who need the engine
under commercial terms. Ask for it at [ask@codestrata.ai](mailto:ask@codestrata.ai).

Versions up to 0.3.1 were released under the MIT License and stay under it. The parts of others in this
package have their own licenses, see [NOTICE](https://github.com/CodeStrata/codestrata-engine/blob/main/NOTICE). Contributions need the
[Contributor License Agreement](https://github.com/CodeStrata/codestrata-engine/blob/main/CLA.md), so that both licenses stay possible. This section explains the
licenses and does not replace them.

## Author

Satish Nampally — https://github.com/sknampally
