# Command line contract

This page is the contract of the `codestrata` command from 0.4.0 on. Programs such as the VS Code extension and CI jobs
can rely on it. A test compares it with the program, so the two cannot differ.

- A command, an option, an exit code or a field that is here keeps its name and meaning. New ones can be added.
- The human text of a command is not part of the contract. Programs read `--json-summary`, `--json` or the reports.
- The commands need no configuration, no key and no network.

The other command groups of v0.3.1 are not part of this version.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | The command ran, and every check that was asked for passed |
| `1` | The command ran, and a check failed: `--fail-on`, `--strict`, `doctor` or `exception check` |
| `2` | The command could not run: a wrong option, a missing folder, an unusable configuration or file |

With code `2`, nothing is on the standard output of `assess --json-summary`. The reasons for `1` and `2`
are on the standard error, except that `doctor` shows its checks on the standard output.

## `codestrata`

| Option | Meaning |
| --- | --- |
| `--version` | Show one line, `codestrata VERSION` |
| `--help` | Show the commands. Every command has this option |

## `codestrata version`

Shows the versions of the command line and engine, Python and the system, the schema version of `.codestrata/index.db`,
the edition and the license. The first line is the same as that of `codestrata --version`. It has no options.

## `codestrata doctor [PATH]`

Checks whether everything is ready. It changes no code, no settings and no row of the index.

| Option | Meaning |
| --- | --- |
| `--config`, `-c` | Check this configuration, not `codestrata.toml` |
| `--json` | Write JSON: `schema` (`codestrata.doctor/v1`), `version`, `ok` and `checks` |

Each entry of `checks` has a `name`, a `status` and a `detail` for people. The names are `python`, `git`, `grammars`,
`config`, `exceptions`, `index` and `mcp`, in this order.

| Status | Meaning | Exit code |
| --- | --- | --- |
| `ok` | Ready | `0` |
| `warning` | An assessment runs, but something is missing in it, such as the history of Git | `0` |
| `not_installed` | An optional part is not there, such as `codestrata[mcp]` | `0` |
| `failed` | An assessment cannot run, a grammar has another version than the engine was tested with, or an exception has no effect because of a mistake in the file | `1` |

## `codestrata init [PATH]`

Writes `codestrata.toml` and `.codestrata/exceptions.yaml`. A file that is already there stays as it is.

| Option | Meaning |
| --- | --- |
| `--config`, `-c` | Where to write the configuration, not `codestrata.toml` |

## `codestrata assess [PATH]`

Writes `report.html`, `assessment.json`, `assessment.sarif`, `TOPOLOGY.html` and `topology.json`.

| Option | Meaning |
| --- | --- |
| `--repo`, `-r` | The folder of the repository, instead of `PATH`. Giving both is a mistake |
| `--output`, `-o` | The folder for the reports. Default: `.codestrata/reports` in the repository |
| `--config`, `-c` | The configuration to use, not `codestrata.toml`. The path starts at the current folder |
| `--no-config` | Ignore `codestrata.toml`, for a repository that you do not trust. Not together with `--config` |
| `--quiet`, `-q` | No summary for people. Errors and failed checks stay on the standard error |
| `--json-summary` | Write exactly one line of JSON to the standard output, and no text for people |
| `--ingest-sarif` | Results of CodeQL, SonarQube, Semgrep, Snyk or Trivy, also as a glob |
| `--sarif-commit` | The commit that those tools checked, if their files do not say it |
| `--packages` | A folder of installed packages, to read the licenses of Python, Java and .NET: `site-packages`, `~/.m2/repository` or `~/.nuget/packages`. Can be given more than once |
| `--fail-on` | `critical`, `high`, `medium`, `low` or `info`: code `1` on an open finding this severe or worse, and on imported results that are stale or could not be used |
| `--strict` | Code `1` when files were excluded, unread or not fully parsed |
| `--write-secrets` | Also write the credentials that were found, unmasked, to the ignored `.codestrata/SECRETS.local.md` |
| `--no-ai` | Has no effect, because no command uses AI |

`--json-summary` works with and without `--quiet`. The line is also written with code `1`. It has these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `repository` | text | The name of the folder of the repository |
| `duration_ms` | whole number | How long the command took |
| `findings` | whole number | How many findings are open |
| `code_health` | number or `null` | From 1 to 10. `null` means unknown, never 0. It is `null` when less than half of the production code was read |
| `prod_coverage_pct` | number or `null` | How much of the production code was read, in percent of its lines, rounded down. `null` without production code |
| `health_status` | text | `scored`, `insufficient_coverage` (less than half was read) or `no_production_code` |
| `run_directory` | text | The folder with the reports |
| `html_report` | text | `report.html` |
| `json_report` | text | `assessment.json` |
| `sarif_report` | text | `assessment.sarif` |
| `topology_report` | text | `TOPOLOGY.html` |

All paths are absolute. As in every output, a text that looks like a credential is masked, also in a path.

```bash
codestrata assess --repo . --output out --quiet --json-summary
```

```json
{"repository": "shop", "duration_ms": 1840, "findings": 2, "code_health": 9.1, "prod_coverage_pct": 100.0, "health_status": "scored", "run_directory": "/work/out", "html_report": "/work/out/report.html", "json_report": "/work/out/assessment.json", "sarif_report": "/work/out/assessment.sarif", "topology_report": "/work/out/TOPOLOGY.html"}
```

Four fields of `assessment.json` say what the first page of the report shows:

| In the file | Meaning |
| --- | --- |
| `first_page` | At most five entries, and often none. Each has `id`, `rule_id`, `kind`, `title`, `places`, `targets`, `why`, `change`, `done_when`, `severity`, `confidence`, `who`, `owner`, `conflicts_with`, `review`, `place` and `evidence_for`. `place` says where a credential is when none is in code that runs, such as `test code`, and is `null` otherwise. Such an entry comes last. `kind` is `fix`, `decide` (a person must answer a question) or `verify` (it may be no problem). The `id` changes when a place is added |
| `first_page_facts` | Counts: `safety` (kinds of safety problems), `secrets_outside_production` (kinds of credentials that are only in tests, samples, documents, copied or generated code), `not_shown`, `not_confirmed` (severe findings behind the one question), `outside_production`, `severe_outside_production`, `other_tools`, `severe_other_tools` and `accepted` (severe ones with an approved exception). `all_clear` is true only when all checks for safety ran and nothing is open or waits for an answer |
| `headline` | The one sentence at the top. `state` is `act` (a safety problem), `ask` (a person must answer something), `cannot_say` (not enough was read or checked) or `clear`, and `text` is the sentence. The words of `text` can change |
| `set_aside_findings` | The ids of findings that stand for a folder with test, sample, copied or generated code |

`next` has the full list of tasks in its own order. A task has `place` with `sample code` when its folder says so.

## `codestrata topology [PATH]`

Writes `TOPOLOGY.html` and `topology.json`.

| Option | Meaning |
| --- | --- |
| `--output`, `-o` | As for `assess`. With `--from`, the default is the folder of that file |
| `--config`, `-c` | As for `assess` |
| `--no-config` | As for `assess` |
| `--from` | Draw only `TOPOLOGY.html` again, from this `topology.json` and with `--controls`. No repository is read, so `PATH` and the configuration are not given. The map is written next to this file or into `--output`, also when that folder is a link |
| `--controls` | A JSON file of another program that gives the map one more lens. Only together with `--from` |

The controls file has these fields. Others are ignored. The engine shows its words and judges nothing.

| Field | Meaning |
| --- | --- |
| `run.commit` | The commit that was checked. It must be the `commit` of `topology.json` |
| `notice` | A text that stands below the counts |
| `frameworks` | A list with `name`, `version` and `counts`, which has a number for each word. A word in capitals such as `NOT_CHECKED` is shown as "Not checked" |
| `map.title` | The name of the lens |
| `map.legend` | What `red`, `yellow` and `green` mean |
| `map.files` | For each path a `level` (`red`, `yellow` or `green`) and `notes`, a list of texts. A file of the map that is not here is shown as not checked |

```bash
codestrata topology --from out/topology.json --controls controls.json
```

## `codestrata health [PATH]`

Shows Code Health, the hotspots and the dead code.

| Option | Meaning |
| --- | --- |
| `--config`, `-c` | As for `assess` |
| `--json` | Write JSON: `health`, `hotspots`, `dead_code` and `limits` |
| `--no-config` | As for `assess` |

## `codestrata next [PATH]`

Shows what to fix first.

| Option | Meaning |
| --- | --- |
| `--config`, `-c` | As for `assess` |
| `--limit` | How many tasks to show, from 1 to 50. Default: 10 |
| `--json` | Write JSON: `tasks` (how many there are), `next` and `limits` |
| `--no-config` | As for `assess` |

## `codestrata pr-check [PR|RANGE|FILE]`

Checks a change. [Check a change](pr-check.md) explains it.

| Option | Meaning |
| --- | --- |
| `--staged` | Check what is staged |
| `--path` | The folder of the repository. Default: the current folder |
| `--config`, `-c` | The configuration to use. Of a file in the repository, the version of before the change counts |
| `--no-config` | As for `assess` |
| `--base` | What a branch or pull request will be merged into |
| `--ingest-sarif` | As for `assess` |
| `--sarif-commit` | As for `assess` |
| `--format` | `text`, `json`, `github`, `sarif` or `html`. Default: `text` |
| `--output` | With `--format html`: the file to write. Without it, the page is the standard output |
| `--description` | A file with the description of the change |
| `--comment` | With `--format github`: a file for the text of a comment |
| `--report-url` | With `--format github`: the `https` address of the HTML report, for a link in the comment. Anything else gives code `2` |
| `--fail-on` | Code `1` on a new finding this severe or worse, and when something could not be checked completely |

With `--format json`, `graph_diff` compares the links between production files before and after the change:

| Field of `graph_diff` | Value |
| --- | --- |
| `status` | `complete`, or `partial` when something can be missing |
| `reasons` | Why the status is `partial`. Empty for `complete` |
| `new_cycles` | Files that need each other in a circle since this change: `files` (the first one also ends the list), and the link that closes it as `source`, `target` and `line`. `package_only` says that it leads through a Python package that can load it in any order |
| `new_crossings` | New links against the layers: `source`, `target`, `line`, `rule`, `configured` and `reason`. With `configured: false`, folder names gave a hint and `rule` can be `null` |
| `new_external_edges` | Data stores and AI services that a file did not connect to before: `path`, `line`, `kind` (`datastore` or `ai_provider`), `name`, `target` (such as `datastore:postgresql` or `ai:openai`) and `via` |
| `broken_cycles` | Cycles that are gone, at most 10, with the fields of `new_cycles`, but without `package_only`. `line` is `null` |
| `edge_counts` | How many links are new and gone: `added` and `removed` |
| `nearby` | For a picture: `files` with the `path` and `change` (`added`, `deleted`, `modified`, `renamed` or `copied`) of the changed files, and at most 60 `links` from and to them with `source`, `target` and `state` (`new`, `gone` or `same`). `more_files` and `more_links` count what is left out |

The same results are findings of the rules `change/new-cycle`, `change/new-crossing` and `change/new-service`, in every
format.

## `codestrata exception propose FINDING [PATH]`

| Option | Meaning |
| --- | --- |
| `--reason` | `false_positive`, `test_fixture`, `accepted_risk` or `compensating_control` |
| `--rationale` | Why the finding can stay, in a sentence |

## `codestrata exception approve EXCEPTION [PATH]`

Only a person at a terminal can approve. Stopping at a question gives code `1`. It has no options.

## `codestrata exception check [PATH]`

Code `1` when an exception expired or has a mistake. It has no options.

## `codestrata mcp [PATH]`

Answers coding agents over standard input and output. It needs `pip install 'codestrata[mcp]'` and has no options.
