# Changelog

All notable changes to CodeStrata Engine (Community Edition) are documented in
this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.1] - 2027-01-01

An assessment of a working folder reads your code, and not what tools put next to it.

### Changed

* Files that Git ignores are not read, for example build output, packages and local settings (EN-41). Before, a folder with
  many of them took minutes. A file that is in Git is always read, whatever `.gitignore` says, so a repository cannot hide
  code this way. Ignored local files such as `.env` are no longer checked for credentials. In a folder without Git nothing changes.
* A Python environment is left out under every name, and no longer only as `.venv` or `venv`, unless it is in Git.

A clean clone has no ignored files, so its results are the same as with 0.5.0.

## [0.5.0] - 2027-01-01

The report starts with what matters to an owner, and a score needs enough code behind it. `pr-check` also shows what a change
does to the links between files, and writes one page to read and share. The commands are the same as in 0.4.1. `pr-check`
has the new format `html` and the new options `--output` and `--report-url`.

### Upgrade from 0.4

* A program that reads `code_health` has to accept `null`, and can read the reason from `health_status`. The field could
  be `null` before, but now this is more common.
* `--fail-on info` can fail where it passed before, on an entry about tests, samples or copied code.
* `pr-check --fail-on medium` can fail where it passed before, on a new cycle or a link against the layers, and
  `--fail-on info` on a new data store or AI service.

### Added

* `pr-check` compares the links between files before and after the change (EN-39). It reports new cycles with their path, new
  links against the configured layers, and data stores and AI services that a file did not connect to before. They are
  findings in every format, and `graph_diff` in the JSON.
* The comment of `pr-check` for GitHub names the files that usually change together with a changed one and are missing.
* `pr-check --format html` writes the result as one page that works offline, without a script, with a picture of the links
  around the change (EN-40). `--output FILE` names the file. `graph_diff.nearby` in the JSON has the data of the picture.
* `pr-check --format github --report-url URL` puts a link to that page into the comment, and the comment also counts the
  import cycles that a change took apart (EN-23).
* `examples/github-actions/pr-check.yml` is a workflow to copy: it checks every pull request, updates one comment and keeps
  the page.
* `pr-check` has less noise: `print` in a Python program for the command line is no debug leftover, a small drop of Code Health
  in a file that stays at 8.0 or more is low, and so is a cycle through an `__init__.py` that Python can load in any order.
  The comment and the page count notes of severity `info` apart.
* The Report Output Exception of the license also names `pr-report.html`, so this page can be shared like the other reports.

### Changed

* A private key is called a private key on the first page, and not a password. A credential that is only in tests, samples or
  the like says so in its title, comes last, and is no alarm at the top of the page (EN-36). An entry of `first_page` has
  the new field `place`, and `first_page_facts` the new count `secrets_outside_production`.
* The report says that it has no date, so that equal code gives an equal file (EN-37).
* No Code Health score when less than half of the production code was read (EN-35). The reports, the map and the command
  line say how much was read and name the languages, and `code_health` is `null`. Until now, a repository with 98% Go
  code got the score of its other 2%.
* `--json-summary` and `assessment.json` have two more fields, `prod_coverage_pct` and `health_status`.
* A folder name no longer hides a problem (EN-38). Security rules also run in tests, samples, copied and generated code,
  where each rule gives one entry for each folder. Below `src/main/`, a package called `samples` or `test` is production code.
  Settings in folders such as `messages` or `locales` are read. `assessment.json` has the new fields
  `coverage.set_aside` and `set_aside_findings`.
* The report starts with at most five things to do, and safety comes first (EN-36). Findings about style, size and
  nesting are no longer among them, and stay in the list of all tasks. Severe findings that only a pattern gave are one question, and the page does not
  say that all is well while it is open. `assessment.json` has the new fields `first_page` and `first_page_facts`.
* `report.html` starts with one sentence, the first things to do and what the scan could not see (EN-37). The numbers follow
  below. `assessment.json` has the new field `headline`.
* Fewer false alarms about credentials: translations of the word password, rules for forms such as
  `required|string|max:500` and version numbers are no credentials. `skipVerifySsl: false` is no finding, and PHP `assert` is one only
  when it runs a text.
* The message about an access token names its service.
* A task of `next` shows the worst of its findings, and code in sample folders ranks last. `--fail-on info` can now fail
  on an entry about tests or copied code.
* The limits say that AI services which the code calls are not listed in this report.
* Fifteen more languages have a name, such as Perl, Elixir and Lua. They have no rules, and count as code that was not read.

## [0.4.1] - 2026-12-29

The commands, their options and the files are the same as in 0.4.0.

### Changed

* The map starts without the links between files. They show for the file or folder you point at or click, and a
  switch draws them for the whole map.
* `report.html` and `TOPOLOGY.html` have the same switch between light and dark as docs.codestrata.ai.
* The package names its license in the current form, `AGPL-3.0-or-later`. The license itself is the same.
* The links in the README also work on PyPI.

### Fixed

* The rule for SQL injection no longer reports a Python statement that is put together only from names in the code
  itself, such as a loop over fixed table names. Parameters and everything else it cannot follow are still reported.
* The rule for unsafe deserialization judges a YAML loader of the same file by its base classes. So a loader based on
  `SafeLoader` is no longer reported, and an unsafe one that only has "Safe" in its name is.
  A loader of another file counts as safe only when it is called `SafeLoader`, `CSafeLoader`, `BaseLoader` or
  `CBaseLoader`.
* The rule for credentials in configuration files no longer reports the name of a color or a size in a design system,
  such as `accent_token: brand_500`. Any other value of such a key is still reported.
* The folders `test-fixtures` and `test_fixtures` count as tests, as `fixtures` does. So their packages are no longer
  in the list of dependencies, and their code does not count as production code.
* The map shows the words of a controls file such as `NOT_CHECKED` as "Not checked".

### Removed

* From the repository, not from the package: the release workflow of our old hosted worker, its checks and its image.

## [0.4.0] - 2026-12-28

A new engine with fewer commands. It needs no configuration, no API key and no network.

### Upgrade from 0.3

* The reports are in `.codestrata/reports`, no longer in `.codestrata-artifacts`.
* Remove the tables of 0.3 from `codestrata.toml`, such as `[ai]` and `[report]`. An old file stops with a message.
* The VS Code extension has to be 0.3.0 or newer.
* The license is now **AGPL-3.0-or-later**, or a commercial license. See *License* below.

### Added

* `codestrata assess` writes `report.html`, `assessment.json`, `assessment.sarif`,
  `TOPOLOGY.html` and `topology.json`. The same code gives the same files. It has `--repo`, `--quiet`
  and `--json-summary`, one line of JSON for programs.
* `TOPOLOGY.html` is an interactive map of the code. It works offline, is light with a button for dark, and prints
  on one page.
* Code Health, hotspots from the history of Git, hidden couplings and dead code, also with `codestrata health`.
  `codestrata next` shows what to fix first.
* `codestrata pr-check` checks a pull request, a range, a diff file or what is
  staged: risk, new findings, Code Health and signs of careless work. It writes
  text, JSON, SARIF, or annotations and a comment for GitHub.
* `--ingest-sarif` adds the results of CodeQL, SonarQube, Semgrep, Snyk or Trivy.
* `codestrata exception propose|approve|check`. A person approves an exception, and it expires after at most a year.
* `codestrata mcp` answers eight questions of coding agents (MCP). It needs
  `pip install 'codestrata[mcp]'`.
* `codestrata version` and `codestrata doctor`, which checks Python, Git, the
  grammars, the configuration, the exceptions, the index and the `[mcp]` extra.
* `codestrata topology --from topology.json --controls FILE` draws the map again with one
  more lens from the file of another program.
* `assessment.json` says for each rule how much it could look at (`looked_at`) and in
  which languages it reads code (`languages`). So a rule that had nothing to read is not
  mistaken for a clean result.
* Licenses are read as SPDX expressions and checked against the official list
  3.29.0. `codestrata assess --packages` reads the licenses of installed Python,
  Java and .NET packages. An unknown license is never taken for an allowed one.
* `docs/cli.md` is the contract of the command line for other programs.

### Changed

* The languages are JavaScript and TypeScript, Python, Java, C# and PHP.
* `codestrata init` writes a small `codestrata.toml` and `.codestrata/exceptions.yaml`.

### Removed

* Telemetry, the AI providers, publishing of reports and reading a repository from its address.
* Every command and option of 0.3 that is not in `docs/cli.md`, and the documentation and JSON schemas of 0.3.

### License

* Versions up to 0.3.1 stay under the MIT License. Scanning a repository does not change the
  license of its code. Contributors agree to `CLA.md`.
* The Report Output Exception in `LICENSE`: the generated reports can be shared and
  hosted without the conditions of the AGPL, also when a modified engine wrote them.

## [0.3.1] - 2026-10-22

### Changed

* Package version in this tree is **0.3.1**. It is not a PyPI release. Public
  installs remain `pip install 'codestrata==0.3.0'`.
* `knowledge.max_json_bytes` configures the file knowledge-store JSON document
  bound. The local default stays **16 MiB** (`16777216`). Hosted worker
  configuration sets **32 MiB** (`33554432`) and does not change the local
  default. The hosted completion persistence cap is a separate **32 MiB** limit.
* Generated HTML reports embed the current website SVG favicon
  (`sha256 cd5eac6e9a8ff66d77b61e8523ee1d280c56d63082a4909902685b72471e008a`)
  as `data:image/svg+xml`. The 0.2.1 favicon was a PNG data URI. Report schema
  remains **1.2**.

## [0.3.0] - 2026-10-08

### Changed

* Engine / CLI package version **0.3.0**. Ruleset schema remains **1.2.0**.
* The effective-ruleset engine digest constant remains **0.2.1**. It is a
  pinned rule-catalog identity for candidate `engine_digest` and is not an
  input to admitted Effective RuleSet seals. Runtime package identity is
  **0.3.0**. New change-cache keys record that runtime version.

### Notes

* This cut is selected and not published. PyPI `0.2.1` stays the rollback identity.
* Local AI remains optional. Hosted baseline trials are a later workflow.
* The 22-repository SV.10 corpus is not in this checkout. That full SV.11 run
  is not recorded as PASS.
* Publication (PyPI, GitHub Release, container registry, Marketplace, docs site)
  is a separate step and is not implied here.

## [0.2.1] - 2026-08-14

### Added

* Consent v2: durable Engine-owned Yes/No for lifecycle telemetry and privacy-safe
  assessment intelligence (`assessment_metadata`), with decline-upgrade and disable
* Privacy-safe assessment intelligence emission (schema 1.0 / 1.1) gated on v2 consent
* Favicon embedded in generated public HTML reports (presentation-only)

### Fixed

* Public report Yes/No feedback acknowledgement under published CSP (nonce +
  `connect-src 'self'`); local offline CSP remains `script-src`/`connect-src` none

### Changed

* Engine / CLI package version **0.2.1** (Community patch on the accepted
  `e818ae6f` release candidate)

### Notes

* Does **not** collect graph telemetry, numeric assessment scores, source uploads,
  or repository identity in report feedback
* Patch validation: five representative frozen repos matched baselines exactly;
  full 22-repo corpus rerun not required
* Publication (PyPI / GitHub Release) is a separate step and is not implied here

## [0.2.0] - 2026-08-11

### Added

* Deterministic multi-head Engineering Assessment with Assessment Overview
* Community report publishing with opaque public report URLs
* Privacy-first telemetry consent (default deny; opt-in is not publish authorization)
* Community Cloud client flows for published reports
* Provider platform: AWS Bedrock live E2E validated; OpenAI/OpenRouter supported
  with qualification (owner live E2E not completed)

### Changed

* Engine package version aligned to the v0.2.0 Community cut
* Community public source is this Engine repository plus `codestrata-examples`.
  The VS Code extension is Marketplace distribution (source private). Platform
  and infrastructure remain private.

### Notes

* This changelog describes the v0.2.0 cut. Publication (PyPI, GitHub Release,
  Marketplace) is a separate step and is not implied by this file.

## [0.1.0] - 2026-07-22

### Added

* CLI (`codestrata version`, `codestrata scan`, `codestrata assess`) with local
  and GitHub sources
* Analysis: detection, analyzers, optional PMD static analysis
* Repository Inventory, Repository Graph, and Assessment Graph
* Deterministic Rule Engine → `findings.json`
* Deterministic Recommendation Engine → `recommendations.json`
* Optional one-call Bedrock AI enrichment → `advisor.json`
* HTML Report (`report.html`) and companion `report.json`
* Deterministic mode (zero AI calls) and AI mode (exactly one call)
* Multi-language detection and evidence: Java, JavaScript/TypeScript, Python,
  PHP, C#/.NET
* Local knowledge store, optional MCP server extra, and Agent Framework
* Execution profiles (`community`, `local`, `enterprise`, `bedrock`, `openai`)
* Open-source documentation, examples, and community files

### Notes

* Deterministic findings and recommendations are the source of truth.
* AI enrichment is interpretive only and does not mutate deterministic artifacts.
* Community defaults include repository assessment, local graphs, deterministic
  rules, and HTML/JSON reports. Organizational Knowledge Graph features and
  Platform services (SSO, billing, multi-tenancy) are not Community defaults.
* This release uses the **CodeStrata** package and CLI exclusively.
* Known limitations: alpha software status; many analysis packs are
  feature-gated and off by default; broader executive report methodology may be
  ahead of runtime presentation.
