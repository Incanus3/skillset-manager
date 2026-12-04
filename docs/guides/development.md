# Development checks

Run these checks from the repository root before committing. In an active
development virtual environment, install the versions used by the
[CI workflow](../../.github/workflows/test.yml):

```sh
python -m pip install ruff==0.17.6 flake8==7.3.0 flake8-file-length==0.1.0
```

```sh
ruff check .
ruff format --check lib tests bin/skillset
flake8 lib tests bin/skillset
```

Ruff runs its default rules plus checks for unused arguments and loop bindings,
explicit exception chaining, `zip()` strictness, and specific, valid lint
suppressions. It caps functions at
30 statements and a cyclomatic complexity of 10. Flake8 caps production and
test files at 650 physical lines. See
[`ruff.toml`](../../ruff.toml) and [`.flake8`](../../.flake8) for the rule settings.

Run `ruff format lib tests bin/skillset` to apply the formatting.

Run the unit suite when changing code or tests:

```sh
python -m unittest discover -s tests
```
