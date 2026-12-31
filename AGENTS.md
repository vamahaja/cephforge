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
- **Code layout (`cephforge/`)**: read
  [`cephforge/README.md`](cephforge/README.md) before changing code. It
  owns the package map, the dependency rule (dependencies only point
  down), the `core/` conventions for errors, logging, secrets and
  configuration, and the steps for adding a provider or a tool. Do not
  restate the layering here: a partial copy is how the two drifted apart
  in the first place.
- **Tests & Configurations**:
  - `tests/unit/`: Unit test suite.
  - `topologies/`: Cluster topologies.
  - `conf/`: Platform and OS configurations (`os/`, `providers/`).
  - `deploy/`: The `Containerfile` and the manifests that run cephforge on a
    platform (`deploy/<platform>/`), with placeholders only; see
    [`deploy/README.md`](deploy/README.md).
  - `docs/`: Guides with placeholder-only credential and configuration
    examples (`docs/<provider>/`, `docs/<tool>/`). The examples use the
    unified schema (`provider.<name>`, `subscription-manager`, `repositories`,
    `manifest`, `registries`) read from `--config`, `CEPHFORGE_CONFIG` or
    `~/.cephforge.yaml` and overlaid by `--credentials`; legacy formats are not
    supported.
  - `templates/`: Starting points for the files a change adds, one
    directory per kind (`templates/docs/` for the guides,
    `templates/deploy/` for a deployment platform). A new or rewritten
    guide is copied from the matching template and keeps its sections in
    the template's order; the `README.md` of the template directory holds
    the rules and the checklist.
- **Validation rule**: When a file under `topologies/`, `conf/` or `docs/`
  changes, `tests/unit/test_conf_examples.py` must still pass (it loads each
  file through the real validation code). When a file under `deploy/`
  changes, `tests/unit/test_deploy_examples.py` must still pass.

## Files you create

Everything you write falls into one of two groups: part of the change, or
not. Only the first group may reach a commit.

- **Part of the change**: source, tests, configurations and guides. Start
  a new file from the matching template in `templates/` and put it where
  its `README.md` says.
- **Everything else goes in `.scratch/`**: plans, notes, drafts, review
  output, saved command output, generated cluster confs, downloaded
  files. It is ignored, it is never referenced from a committed file, and
  nothing in it is ever added to a commit. Create it when you need it.
- **Credentials never go in the working tree**, not even ignored. A file
  that is ignored is still one `git add -f`, one `tar` or one careless
  glob away from being published. Put the real configuration in
  `~/.cephforge.yaml`, or point `CEPHFORGE_CONFIG` at a path outside the
  repository, and give it mode 0600. The unit tests need no credentials
  and no network, so a test run never needs one.
- **Point run output away from the tree**: pass `--output-cluster-conf`
  and `--log-dir` a path under `.scratch/` or outside the repository. A
  cluster conf holds hostnames, addresses and a key path.
- **Untrusted downloads** (images, archives, anything fetched from a URL)
  go in their own new, empty directory under `.scratch/`. Never run an
  interpreter or a build tool from inside it; pass the path as an
  argument instead.
- **Temporary files outside the repository** belong under `$TMPDIR`, with
  the run id or the branch name in the file name so that two runs cannot
  collide. Remove what you created when you are done.
- **Do not force-add an ignored path.** If a file is ignored and you
  believe it belongs in the repository, say so and ask; do not use
  `git add -f`.
- **Keep `.gitignore` about the project**, not about you: a pattern there
  must make sense for every contributor. Put personal or machine-specific
  entries in `.git/info/exclude`. If a generated artifact keeps appearing
  in `git status`, add an ignore rule for it rather than deleting it by
  hand each time, and say that you did.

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
  images (prefer Red Hat registry images, run as non-root). The one exception
  is `deploy/Containerfile`, which is based on `python:3.12-slim`; it still
  runs as non-root and pins `uv` to an exact version, which
  `tests/unit/test_deploy_examples.py` enforces.
- Validate inputs and avoid logging sensitive data.
- Update `README.md` (and the guides in `docs/`) when adding or changing
  scripts or their usage.

## Validation

Run the relevant checks for any code you change before considering work
complete. CI runs these checks in `.github/workflows/ci.yml` on pushes to
`main` and pull requests. Use Python 3.12 and
[uv](https://docs.astral.sh/uv/):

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

When `deploy/` changes, CI also builds the image and runs it, so do the same
with Docker or Podman:

```
docker build -f deploy/Containerfile -t cephforge:ci .
docker run --rm cephforge:ci --help
docker run --rm cephforge:ci cluster deploy --help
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
