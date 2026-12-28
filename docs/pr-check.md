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
| `--format text\|json\|github\|sarif` | How to show the result |
| `--base REF` | What a branch or pull request will be merged into |
| `--fail-on SEVERITY` | Exit with 1 on a new finding this severe or worse, and when something could not be checked completely |
| `--description FILE` | The description of the change. In GitHub Actions, it comes from the event |
| `--comment FILE` | With `--format github`: the text of a comment. The file is empty when all is well |

The exit code is 0 when the check ran, 1 when `--fail-on` found something and 2 for a mistake in the command.

## In GitHub Actions

```yaml
on: pull_request
permissions:
  contents: read
jobs:
  codestrata:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: pip install codestrata
      - run: codestrata pr-check --base "origin/$GITHUB_BASE_REF" --format github --fail-on high
        # Never put the title or the branch name of a pull request into a command.
```

The findings appear on the lines of the pull request. The same text as in the comment is on the page of the run.
`--comment FILE` writes it for a bot that posts it. The first line of the comment is always the same, so that the bot
can update its own comment.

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
