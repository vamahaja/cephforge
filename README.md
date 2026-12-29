# cephforge

cephforge is a command-line toolkit for forging Ceph test environments: the
tools to provision clusters, look up builds and, over time, run tests. The name
combines *Ceph* with *forge*, a workshop where things are built and shaped.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- An account and credentials for a supported provider
- An SSH key pair, and network access from this host to the created systems

Install the dependencies with:

```
uv sync
```

## Getting started

1. Prepare the inputs of a tool (configuration and credentials, a topology and
   an OS configuration for `provision`), see the [guides](docs/README.md).
2. Run the tool, for example `uv run cephforge provision up --help`.

To provision a topology and bootstrap Ceph on it in one run:

```
uv run cephforge cluster deploy --topology <topology.yaml> --provider <provider> \
    --os-conf <os-conf.yaml> --env <name> --output-cluster-conf <cluster-conf.yaml> \
    --release 9.1 --build latest
```

## Configuration and credentials

The tools read one unified YAML schema; the legacy `globals.*-credentials`,
`cdn_credentials` and `repo.local` formats are not supported:

```yaml
provider:
  ocpvirt: {token: "<token>"}            # see docs/ocpvirt/cred-example.yaml
  ibmc: {api_key: "<api-key>"}           # see docs/ibmc/cred-example.yaml
  onecloud: {api_key: "<api-token>"}     # see docs/onecloud/cred-example.yaml
subscription-manager:                    # optional, see docs/provision/README.md
  cdn: {username: "<user>", password: "<password>"}
  stage: {username: "<user>", password: "<password>"}
repositories:
  local:
    rhel-9: ["<mirror-repo-url>"]
registries:                              # optional, see docs/cluster/README.md
  "<registry-host>": {username: "<user>", password: "<password>"}
manifest:                                # see docs/manifest/config-example.yaml
  token_env: QE_CEPH_MANIFEST_TOKEN
```

The base configuration file is the first of:

1. `--config <FILE>` (must exist)
2. the `CEPHFORGE_CONFIG` environment variable (must name an existing file)
3. `~/.cephforge.yaml`, if it exists

Without any of them the base configuration is empty. `--credentials <FILE>`
is optional; its sections are deep-merged over the base configuration and win
over it. `--config` and `--credentials` are accepted by `provision up`,
`cluster deploy`, `provision status`, `provision destroy` and
`provision datasource`; `manifest list` accepts `--config`. Keep files with
secrets out of version control and set their mode to 0600.

## Tools

| Tool | Purpose |
| --- | --- |
| `provision` | Provision and manage Ceph test clusters, and import OCP Virt images as DataSources (`provision datasource`). |
| `cluster` | Deploy Ceph clusters: provision, install prerequisites, bootstrap and validate. |
| `manifest` | Look up Ceph build details. |

Use `uv run cephforge <tool> <command> --help` for all options. Each run writes
a log file, see the guide of the tool for its location and levels.

## Documentation

| Topic | Contents |
| --- | --- |
| [Guides](docs/README.md) | How to use each tool and provider. |
| [Topologies](topologies/README.md) | Cluster topology definitions. |
| [OS configurations](conf/os/README.md) | Images and settings of the systems to create. |
| [Provider configurations](conf/providers/README.md) | Settings of each provider. |

## Contributing

Run these checks from the repository root before submitting a change. The
tests need no network or cloud account.

```
uv sync                                    # install the dependencies
uv run pytest tests                        # unit tests
uv run ruff check                          # lint
uv run ruff format --check --diff .        # formatting
uv run yamllint -d relaxed --no-warnings . # YAML files
uv run cephforge --help                    # the CLI starts
uv run cephforge cluster deploy --help     # a command starts
uv lock --check                            # the lock file is up to date
```

[Ruff](https://docs.astral.sh/ruff/) is configured in `pyproject.toml`. Fix
findings automatically with `uv run ruff check --fix` and
`uv run ruff format .`.

To add a tool or provider, follow "Adding a guide" in
the [guides index](docs/README.md).
