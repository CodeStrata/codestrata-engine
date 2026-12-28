# Contributing to CodeStrata Engine

Thanks for contributing to the Community Edition Engine.

How to use CodeStrata is at [docs.codestrata.ai](https://docs.codestrata.ai).

## Development setup

You need Python 3.12 or newer. From a clone of `codestrata-engine`:

```bash
python3.12 -m venv .venv
source .venv/bin/activate   # Windows: .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

## Checks

Run these before you open a pull request:

```bash
ruff check src tests
ruff format --check src tests
mypy --strict src
pytest
```

## Guidelines

* Prefer small, focused pull requests.
* The same code must always give the same result. Findings come from fixed rules, never from AI.
* A security, suppression or dead code rule needs a test where it applies and one where it must not.
* When something could not be checked, say so. It must never look clean.
* The command line in [docs/cli.md](docs/cli.md) is a contract. A test compares it with the program.
* Do not commit secrets, `.env` files or reports.
* Follow the [Code of Conduct](CODE_OF_CONDUCT.md).

This repository is generated from a private one. We bring an accepted pull request in there, and it comes back with the next
export.

## Reporting security issues

See [SECURITY.md](SECURITY.md). Do not open public issues for vulnerabilities.

## License

CodeStrata Engine is licensed under the GNU AGPL-3.0-or-later ([LICENSE](LICENSE)), and also under a
commercial license ([Dual Licensing](README.md#dual-licensing)). For both to stay possible, every
contributor agrees to the [Contributor License Agreement](CLA.md) once: write its sentence in your
first pull request. You keep the copyright to your work.
