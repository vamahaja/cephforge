# AGENTS.md

Guidance for AI coding agents working in this repository.

## Project overview

This repository contains cephforge, a command-line toolkit for forging Ceph
test environments (provisioning, build lookup and, later, tests). See
the [README](README.md) for details.

## Project structure

- **Entry point**: The `cephforge` command (`[project.scripts]` in
  `pyproject.toml`) is handled by `cephforge/cli/__init__.py`, which
  dispatches `cephforge <tool> <command>`.
- **Code layout (`cephforge/`)**:
  - `cli/`: CLI tools (`cli/provision/` provisions clusters and imports OCP
    Virt images as DataSources with `provision datasource`, `cli/cluster/`
    deploys Ceph, `cli/manifest/` lists builds).
  - `core/`: Shared foundations (exceptions, logger, SSH, models, configuration).
  - `providers/`: Provider implementations (`providers/<provider>/` and the
    provisioner).
  - `manifest/`: Read-only access to the `qe-ceph-manifest` repository.
  - `cluster/`: Ceph deployment (build resolution, `cephadm` bootstrap,
    validation) on provisioned nodes.
  - `ceph/`: Ceph operations (planned).
- **Dependencies**: Dependencies only point down:
  - `cli` -> `cluster` -> `providers` -> `core`
  - `cluster` -> `manifest` -> `core`
  - `cli` -> `manifest` -> `core`
- **Tests & Configurations**:
  - `tests/unit/`: Unit test suite.
  - `topologies/`: Cluster topologies.
  - `conf/`: Platform and OS configurations (`os/`, `providers/`).
  - `docs/`: Guides with placeholder-only credential and configuration
    examples (`docs/<provider>/`, `docs/manifest/`). The examples use the
    unified schema (`provider.<name>`, `subscription-manager`, `repositories`,
    `manifest`, `registries`) read from `--config`, `CEPHFORGE_CONFIG` or
    `~/.cephforge.yaml` and overlaid by `--credentials`; legacy formats are not
    supported.
- **Validation rule**: When a file under `topologies/`, `conf/` or `docs/`
  changes, `tests/unit/test_conf_examples.py` must still pass (it loads each
  file through the real validation code).

## Guidelines

- Keep changes minimal and focused on the requested task.
- Follow the existing style and conventions of the files you edit.
- When implementing new features, check the [cephci
  repository](https://github.com/red-hat-storage/cephci/) for existing
  reference code and adapt it into the cephforge framework format and
  conventions.
- Do not commit secrets, credentials, private keys, or `.env` files. Use
  environment variables or a secrets manager. The only exception is the public
  SSH keys of the CI users in `conf/os/`.
- Use TLS 1.2+ for network communication and never disable certificate
  validation.
- Use the latest stable, actively maintained versions of packages and container
  images (prefer Red Hat registry images, run as non-root).
- Validate inputs and avoid logging sensitive data.
- Update `README.md` (and the guides in `docs/`) when adding or changing
  scripts or their usage.

## Validation

Run the relevant checks for any code you change before considering work
complete. CI runs these checks in `.github/workflows/ci.yml` on pushes to `main`
and pull requests. Use Python 3.12 and [uv](https://docs.astral.sh/uv/):

```
uv lock --check
uv sync --frozen
```

Then run, from the repository root:

```
uv run pytest tests
uv run ruff check
uv run ruff format --check --diff .
uv run mypy
uv run yamllint -d relaxed --no-warnings .
uv run cephforge --help
uv run cephforge cluster deploy --help
uv run cephforge provision up --help
uv run cephforge provision destroy --help
uv run cephforge provision status --help
uv run cephforge provision datasource --help
uv run cephforge manifest list --help
```

Ruff (`[tool.ruff.lint]` in `pyproject.toml`) enables `E`, `F`, `W`, `I`,
`B` (bugbear), and `S` (bandit security) rules with test-specific
`per-file-ignores`; mypy checks `cephforge/` with Python 3.12.

Pin new dependencies to verified latest stable versions in `pyproject.toml`
and refresh the lock with `uv lock`.

## Commits

- Keep the commit subject under 79 characters.
- Keep the description short, with each line under 79 characters.
- Sign off every commit (`git commit -s`) so it carries a `Signed-off-by`
  line.
