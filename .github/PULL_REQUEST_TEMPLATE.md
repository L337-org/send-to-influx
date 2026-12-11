## Summary

<!-- What does this change do, and why? -->

## Test plan

<!-- How did you verify this? e.g. `.venv/bin/pytest -v`, `.venv/bin/ruff check .`, `.venv/bin/mypy toinflux sendtoinflux.py`, manual steps. -->

## Checklist

- [ ] `.venv/bin/pytest -v`, `.venv/bin/ruff check .`, `.venv/bin/ruff format --check .`, `.venv/bin/pydoclint toinflux sendtoinflux.py scripts packaging`, and `.venv/bin/mypy toinflux sendtoinflux.py` all pass locally
- [ ] If this adds a new data source: the ["Checklist when adding a new data source"](https://github.com/L337-org/send-to-influx/blob/main/CONTRIBUTING.md#checklist-when-adding-a-new-data-source) in `CONTRIBUTING.md` has been followed (factory registration, tests, `example_settings.yaml`, README/UNITS.md)
- [ ] If this changes CLI flags, settings keys, or retry/exit-code behaviour: `README.md` and `AGENTS.md` are updated
