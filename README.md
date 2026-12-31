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

1. Prepare the inputs of a tool: the
   [configuration](docs/configuration/README.md) and, for `provision` and
   `cluster`, a [topology](topologies/README.md) and an
   [OS configuration](conf/os/README.md). The
   [guides](docs/README.md) walk through each provider.
2. Run the tool, for example `uv run cephforge provision up --help`.

To provision a topology and bootstrap Ceph on it in one run:

```
uv run cephforge cluster deploy --topology <topology.yaml> --provider <provider> \
    --os-conf <os-conf.yaml> --env <name> --output-cluster-conf <cluster-conf.yaml> \
    --release 9.1 --build latest
```

## Configuration

Every tool reads one unified YAML schema (provider credentials,
repositories, registry logins and the manifest repository) from the first
of `--config <FILE>`, `$CEPHFORGE_CONFIG` or `~/.cephforge.yaml`,
optionally overlaid by `--credentials <FILE>`. The schema, the resolution
rules and which tool reads which section are in the
[configuration guide](docs/configuration/README.md).

## Tools

| Tool | Commands | Guide |
| --- | --- | --- |
| `provision` | `up`, `status`, `destroy`, `datasource` | [Provision](docs/provision/README.md) |
| `cluster` | `deploy` | [Cluster](docs/cluster/README.md) |
| `manifest` | `list` | [Manifest](docs/manifest/README.md) |

Use `uv run cephforge <tool> <command> --help` for all options. Each run
writes a log file, see the guide of the tool for its location and levels.

## Documentation

| Topic | Contents |
| --- | --- |
| [Guides](docs/README.md) | How to use each tool and provider. |
| [Configuration](docs/configuration/README.md) | The unified schema and how the files resolve. |
| [Container image](docs/container/README.md) | Build and run cephforge in a container; see also [Deployment](deploy/README.md). |
| [Topologies](topologies/README.md) | Cluster topology definitions. |
| [OS configurations](conf/os/README.md) | Images and settings of the systems to create. |
| [Provider configurations](conf/providers/README.md) | Settings of each provider. |
| [Templates](templates/README.md) | Starting points for the files a change adds. |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the checks to run before
submitting a change, and "Adding a guide" in the
[guides index](docs/README.md) for a new tool or provider.
