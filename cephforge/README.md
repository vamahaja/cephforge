# The `cephforge` package

How the source is organised and what a change may depend on. This page is
for people working on the code; the guides under
[`docs/`](../docs/README.md) are for people running the tools, and
[CONTRIBUTING.md](../CONTRIBUTING.md) has the checks to run.

It deliberately stays at the level of packages. What a single module does
is in its docstring, which is the first thing to read once this page has
sent you to the right directory.

## Packages

| Package | Holds |
| --- | --- |
| `cli/` | The `cephforge` entry point and one sub-package per tool (`cli/provision/`, `cli/cluster/`, `cli/manifest/`): argument parsing, input validation, exit codes. No cloud or SSH work. |
| `cluster/` | Deployment of Ceph on provisioned nodes: build resolution, `cephadm` bootstrap, the `-c` options of a deployment and the post-bootstrap checks. |
| `providers/` | Everything that talks to a cloud. `providers/<name>/` implements one provider; the modules beside them (`provisioner`, `status`, `destroyer`, `runner`, `base`, `factory`, `prereq`, `common`) are provider-independent orchestration. |
| `manifest/` | Read-only access to the qe-ceph-manifest repository: its client, configuration, models and filters. Creates and changes nothing. |
| `core/` | Foundations used everywhere: configuration loading, the YAML template validators, models, SSH, logging and exceptions. Depends on nothing else in the package. |

`ceph/` (Ceph operations on a deployed cluster) is planned and does not
exist yet.

## Dependency rule

Dependencies only point down, never sideways between tools and never back
up:

```
cli  ->  cluster  ->  providers  ->  core
cli  ->  manifest ->  core
cluster -> manifest -> core
```

So `core/` imports nothing else in the package, `providers/` may use
`core/`, and only `cli/` may use everything. A provider never imports
another provider, and `manifest/` never imports `providers/` or
`cluster/`. If a change needs an import that points the wrong way, the
shared part belongs in `core/` (or in `providers/` for provider-independent
orchestration), not in an upward import.

`cli/cluster/deploy.py` importing `cli/provision/up.py` is not an
exception: `cluster deploy` is `provision up` plus the build arguments, and
both are in `cli/`.

## Conventions in `core/`

- **Errors**: raise `ValidationError` from `core/exceptions.py` for bad
  input, so the CLI can turn it into exit code 2. Validation messages name
  the offending key, never its value, and never include file content.
- **Logging**: get a logger with `core/logger.py`; never `print`. Secrets
  are masked in the log, so no credential, token or password is formatted
  into a message.
- **Secrets to a node**: pass them on the standard input of a command, not
  on a command line, where the process list of the node would show them.
- **Configuration**: read it through `core/config.py` rather than opening
  a file, so that `--config`, `CEPHFORGE_CONFIG`, `~/.cephforge.yaml` and
  `--credentials` resolve the one documented way (see the
  [configuration guide](../docs/configuration/README.md)).
- **YAML documents**: topologies and cluster confs are validated by the
  versioned validators in `core/templates.py`; extend a validator rather
  than checking keys at the point of use.

## Adding a provider

1. Create `providers/<name>/` with at least `config.py` (its section of
   the configuration and its `-c` keys), `api.py` (the client), `node.py`
   and `provider.py` (the `CloudProvider` subclass from
   `providers/base.py`).
2. Register the class in `providers/factory.py`.
3. Add the provider to the `--provider` choices and to the OS
   configurations in `conf/os/<name>/`; add provider configuration files
   under `conf/providers/<name>/` if it needs any.
4. Write the guide from
   [`templates/docs/provider-guide.md`](../templates/docs/provider-guide.md)
   and add its row to the [docs index](../docs/README.md#layout).

## Adding a tool or a command

1. Add `cli/<tool>/<command>.py` with `add_arguments(parser)` and
   `run(args)` returning an exit code from `cli/exit_codes.py`, and wire it
   into the sub-command of `cli/__init__.py`.
2. Keep the work out of `cli/`: the command validates its inputs and then
   calls into `cluster/`, `providers/` or `manifest/`.
3. Write the guide from
   [`templates/docs/tool-guide.md`](../templates/docs/tool-guide.md), and
   add the command to the [root README](../README.md) table and to the
   help-command list in [CONTRIBUTING.md](../CONTRIBUTING.md) and
   `.github/workflows/ci.yml`.
