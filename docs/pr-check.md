# Check a change

`codestrata pr-check` compares a change with the code before it. It shows the risk of the change, the findings that it
brings in, the Code Health that it costs and signs of careless work. It uses no network, no API key and no AI.

```bash
codestrata pr-check --staged                      # what is staged, before a commit
codestrata pr-check                               # this branch against the default branch
codestrata pr-check main...HEAD                   # a range
codestrata pr-check 123                           # a pull request that is in the clone
codestrata pr-check change.diff                   # a diff file, with fewer checks
codestrata pr-check --ingest-sarif codeql.sarif   # with the results of other tools
```

| Option | Effect |
| --- | --- |
| `--format text\|json\|github\|sarif\|html` | How to show the result |
| `--output FILE` | With `--format html`: the file to write, instead of the standard output |
| `--base REF` | What a branch or pull request will be merged into |
| `--fail-on SEVERITY` | Exit with 1 on a new finding this severe or worse, and when something could not be checked completely |
| `--description FILE` | The description of the change. In GitHub Actions, it comes from the event |
| `--comment FILE` | With `--format github`: the text of a comment. The file is empty when all is well |
| `--report-url URL` | With `--format github`: the `https` address of the HTML report, for a link in the comment |

The exit code is 0 when the check ran, 1 when `--fail-on` found something and 2 for a mistake in the command.

## A page to read and share

```bash
codestrata pr-check --format html --output pr-report.html
```

This writes one HTML file. Its first card says whether the change passes `--fail-on`, and why: the risk and how many new
findings, cycles, layer crossings, AI or data services and missing partners there are. Below are the findings, the Code Health before and after, the hotspots, the files that
depend on the change and those that are missing. A picture shows the changed files between those that use them and those
that they use, with new cycles, new links between layers and new data stores or AI services. The page has a dark theme
and can be printed. It works offline: it has no script and loads nothing, and it needs no server.

## In GitHub Actions

Copy [`examples/github-actions/pr-check.yml`](../examples/github-actions/pr-check.yml) to `.github/workflows/`. It needs no
key and no account, and every pull request gets the check, one comment and the visual report.

- **On the lines of the pull request:** the findings. The text of the comment is also on the page of the run.
- **The comment:** one, which every run updates. It goes away when all is well again.
- **The report:** kept with the run, also when the check failed. The link in the comment opens it in the browser, for people
  who can read the repository. It has paths and masked findings.
- **Rights:** the workflow reads the code and writes the comment, and no text of the pull request gets into a command. For a
  pull request from a fork, GitHub gives no right to write, so there is no comment, but everything else is there.

Change `--fail-on high` to choose what fails the check, or leave it out. The check also fails when something could not be
checked. The workflow is for github.com, because the artifact action does not run on GitHub Enterprise Server.

### The comment

The comment says what is new, and also what the change solved: old findings and import cycles that are gone. There is no
comment at all when there is no new finding above `info`, no new cycle, layer crossing or service, and nothing that could not be
checked. `--comment FILE` writes its text, and the first line is always the same, so that a bot can update its own comment.
`--report-url` adds a link to the HTML report. It takes only a plain `https` address and stops with code 2 on anything else.

## Links between files

`pr-check` compares the links between production files before and after the change, without a new index:

| What | Finding |
| --- | --- |
| Files need each other in a circle, and did not before | `change/new-cycle`, medium. The message has the whole path, such as `a.py -> b.py -> c.py -> a.py` |
| A link against `[policy] layers` in `codestrata.toml`, or from an `api` folder to an `internal` one | `change/new-crossing`, medium |
| The same without `layers`, or code in a folder such as `components` that imports from one such as `database` | `change/new-crossing`, info. It is a hint from folder names |
| A file connects to a data store or an AI service for the first time | `change/new-service`, info |

- A cycle of before is not reported again. A new file in an old cycle gives one finding, not one for each import. Cycles
  that are gone are listed and cost nothing.
- Imports that are only for types, below `if TYPE_CHECKING:` or with `import type`, close no cycle. `assess` counts them.
- In Python, a cycle through an `__init__.py` is low when it does no harm: the file only passes names on, everything in the
  cycle is inside its package, and what it closes is `from package import submodule`. Python can load that in any order.
  It stays medium when a file takes a name such as a class from `__init__.py`, when `__init__.py` has code of its own, or
  when the cycle leaves the package, because then the order of the imports can break the program.
  An old cycle is new when `__init__.py` now gives a value to the name of the submodule that a file in the cycle takes.
  That is not seen when `__init__.py` had code of its own before.
- In Java, C# and PHP, exact calls and base types count too. Within one folder, such a cycle is low.
- Together these findings give at most 25 points of the risk. Notes of severity `info` give none, but the comment shows them.
- A service is known by its library, such as `openai`, `@anthropic-ai/sdk` or `psycopg`, or by a fixed address in the code.
  No environment is read and no code is run, so a service that only a setting names is not seen. The result never shows an
  address from the code. Tests, documentation and comments do not count.
- When a changed file or one behind a new link could not be read, or a limit was reached, the result is `partial` and
  `--fail-on` fails. The list of cycles that are gone ends after ten without that.
- An import whose target is only known while the program runs, such as `require(name)`, has no link. A new one is named in
  the limits of the result. A name that production code gets through a file in a test folder has no link either.
  Nor is a crossing found when a second file, itself unchanged, passes a moved name on under another name.

## What is only low

- **Code Health:** a drop is low when it is below 1 point, or when it is below 2 points and the file still has 8.0 or more.
  Any other drop is medium, and so is every drop that takes a file from 6.0 or more to below 6.0.
- **Output:** `print` in a Python program for the command line is meant: a file with `if __name__ == "__main__":`, or one
  that imports `argparse`, `click` or `typer`. In other files, a new `print` is a debug leftover when the file had none
  before. A breakpoint always is one. So a change that makes a program out of a module also ends this check for it.
- Notes of severity `info` are counted apart, as in `5 new findings (+1 info)`, and alone they are no reason for a comment,
  except for new links between files.

## What a change cannot do

- No text in the change, its description or a comment switches a check off. Only an entry in
  `.codestrata/exceptions.yaml` that a person approved can, and only the one from before the change counts. The same is
  true for `codestrata.toml`.
- A check that could not run, or could not read everything, says so. It never counts as clean, and `--fail-on` fails.
  This also happens when the files on the disk are not those of the change, for example when only a part of a file is
  staged. For the other files, `pr-check` compares the disk with the change: an import of a new file that is not staged
  is a finding, and a use that is corrected only on the disk is something that could not be checked.
- Results of other tools count only when they are about exactly the code that is checked. A run for another commit fails
  `--fail-on` even when it has no results.
