# Contributing

## Setup

[uv](https://docs.astral.sh/uv/) and Python 3.12 are the only
prerequisites.

```
uv lock --check     # the lock file matches pyproject.toml
uv sync --frozen    # install exactly the locked dependencies
```

Use `uv sync` instead of `uv sync --frozen` while you are adding a
dependency, and refresh the lock with `uv lock`. Pin new dependencies to a
verified latest stable version in `pyproject.toml`.

## Checks

Run these from the repository root before submitting a change. They are
the checks of [`.github/workflows/ci.yml`](.github/workflows/ci.yml), which
runs on pushes to `main` and on pull requests. None of them needs network
access or a cloud account.

```
uv run pytest tests                        # unit tests
uv run ruff check                          # lint
uv run ruff format --check --diff .        # formatting
uv run mypy                                # type check
uv run yamllint -d relaxed --no-warnings . # YAML files
uv run cephforge --help
uv run cephforge cluster deploy --help
uv run cephforge provision up --help
uv run cephforge provision status --help
uv run cephforge provision destroy --help
uv run cephforge provision datasource --help
uv run cephforge manifest list --help
```

When you change a file under `deploy/`, CI also builds the image and runs it.
Do the same with Docker or Podman; unlike the checks above, this one pulls
images from the network:

```
docker build -f deploy/Containerfile -t cephforge:ci .
docker run --rm cephforge:ci --help
docker run --rm cephforge:ci cluster deploy --help
```

[Ruff](https://docs.astral.sh/ruff/) is configured in `pyproject.toml`
(`E`, `F`, `W`, `I`, `B` and `S` rules). Fix findings automatically with
`uv run ruff check --fix` and `uv run ruff format .`. mypy checks
`cephforge/` with Python 3.12.

## Conventions

- [`cephforge/README.md`](cephforge/README.md) describes how the package
  is organised: the dependency rule, the conventions for errors, logging,
  secrets and configuration, and the steps for adding a provider or a
  tool. Read it before changing code.
- A change to a file under `topologies/`, `conf/` or `docs/` must keep
  `tests/unit/test_conf_examples.py` passing: it loads each file through
  the real validation code and scans the YAML files under `docs/` for
  secrets and real hosts.
- A change to a file under `deploy/` must keep
  `tests/unit/test_deploy_examples.py` passing: it checks the
  `Containerfile` and the manifests for a non-root user, a pinned `uv`, a
  hardened Pod and no secrets.
- Documentation starts from a template in
  [`templates/docs/`](templates/docs/README.md) and keeps the sections in
  the template's order; a deployment platform starts from
  [`templates/deploy/`](templates/deploy/README.md).
- Never commit secrets, credentials, private keys or `.env` files. The
  only exception is the public SSH keys of the CI users in `conf/os/`.
- Update the guides in `docs/` when you add or change a command or its
  options.

## Commits

- Keep the commit subject under 79 characters.
- Keep the description short, with each line under 79 characters.
- Sign off every commit (`git commit -s`) so that it carries a
  `Signed-off-by` line.
