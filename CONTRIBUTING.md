# Contributing

Issues and pull requests are welcome. Please keep changes focused, include tests, and say in
the pull request what you changed and how you checked it.

Security problems: please do not open a public issue. Use **Security → Report a
vulnerability** on GitHub instead.

## Development setup

Start the stack as described in [Quick start](README.md#quick-start), then run the same
checks as CI:

```bash
make ci      # lint, type checks, tests, dependency audit, n8n workflow checks
make smoke   # end-to-end test against the running stack
```

More in [Development](README.md#development). `make help` lists every target.

## Dependencies

Python dependencies are locked with hashes. Edit the `requirements*.in` files, then run
`make lock`. Use releases that are at least a week old.

## Analysis changes

Changes to prompts, log context or models should be measured with
`scripts/evaluate_analysis.py` and the numbers added to the results, including regressions.
