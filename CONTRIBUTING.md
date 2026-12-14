# Contributing

Atom Server is the Windows GPU node of [Atom](https://github.com/glyfo/atom). Issues and pull requests are welcome.

## Set up

Python 3.10 or later. There are no runtime dependencies; the tools below are for development.

```bash
pip install ruff mypy coverage
python -m unittest discover -s tests -t . -p "test_*.py"   # no GPU needed
ruff check src tests
mypy
```

## Rules

- A change comes with a test. The tests use fake runtimes, so they need no GPU and no network.
- The package is layered: a module imports only the ones below it (`tests/test_package.py` checks it).
- A change to a route changes `contract/atom-server-api.v1.json` too, then `python scripts/build_openapi.py` to update `contract/openapi.json`. Clients are tested against that contract.
- Keep `CHANGELOG.md` up to date, and raise the version in `src/atom_server/__init__.py` only for a release.
- Commit messages say what changes and why, in the imperative.

## Releasing

Tag `v<version>` on `main`. The workflow checks the tag against the version, runs the suite, builds `atom-server-<tag>.zip` with its `.sha256`, and publishes both.
