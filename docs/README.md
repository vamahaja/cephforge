# Documentation

Guides for provisioning Ceph test clusters with `cephforge provision up`,
for deploying Ceph on them with `cephforge cluster deploy` and for reading
builds with `cephforge manifest list`, one directory per tool and per
provider. The provider guides explain how to create the inputs of a run;
the configurations themselves are the
[topologies](../topologies/README.md), the
[OS configurations](../conf/os/README.md) and the
[provider configurations](../conf/providers/README.md).

## Layout

| Guide | Contents |
| --- | --- |
| [Cluster](cluster/README.md) | `cephforge cluster deploy`: build options, bootstrap, registry credentials and validation. |
| [Cluster conf](cluster-conf/README.md) | The file written by `--output-cluster-conf`: format, a sample and the commands to create, re-collect (`provision status`) and destroy a run. |
| [Configuration](configuration/README.md) | The unified YAML schema, how `--config`, `CEPHFORGE_CONFIG`, `~/.cephforge.yaml` and `--credentials` resolve, and which tool reads which section. |
| [Container image](container/README.md) | The `Containerfile`: image layout, user, entrypoint, the build command and a `podman run` example with the configuration and SSH key mounted read-only. |
| [IBM Cloud VPC](ibmc/README.md) | Credentials, VPC platform files, placement and DNS. |
| [Manifest](manifest/README.md) | `cephforge manifest list`: the qe-ceph-manifest format, filters, and the configuration of the manifest repository and its authentication. |
| [OCP Virtualization](ocpvirt/README.md) | Credentials, namespace configs, sizing and quota checks. |
| [OneCloud](onecloud/README.md) | Credentials, site resources (project, VLAN, image) and OS configurations. |
| [Provision](provision/README.md) | `cephforge provision up`, `status`, `destroy` and `datasource`: options, behaviour, exit codes and logging. |

## Related configurations

| Topic | Contents |
| --- | --- |
| [Topologies](../topologies/README.md) | Cluster topology definitions, passed with `--topology`. |
| [OS configurations](../conf/os/README.md) | OS configurations, passed with `--os-conf`. |
| [Provider configurations](../conf/providers/README.md) | Provider settings, e.g. the OCP Virt namespace configs. |

## Adding a guide

Every guide follows one of the [documentation
templates](../templates/docs/README.md), so that the same kind of page has
the same sections in the same order:

| New page | Template |
| --- | --- |
| A CLI tool and its commands | [tool-guide.md](../templates/docs/tool-guide.md) |
| A provider | [provider-guide.md](../templates/docs/provider-guide.md) |
| A file format or artifact | [reference-guide.md](../templates/docs/reference-guide.md) |

- Create a directory named after the provider (as used by `--provider`) or the
  tool with a `README.md` copied from the template, and add a row to the layout
  table.
- Keep credential or configuration examples next to the guide
  (`cred-example.yaml`, `config-example.yaml`), with placeholders only;
  never commit secrets, keys or real hostnames. The unit tests validate the
  examples and scan every YAML file below this directory for secrets and
  real hosts.
- Work through the
  [checklist](../templates/docs/README.md#checklist-for-a-new-guide) before
  submitting the change.
