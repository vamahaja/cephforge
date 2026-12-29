# Documentation

Guides for provisioning Ceph test clusters with `cephforge provision up`, one directory per
provider, for deploying Ceph on them with `cephforge cluster deploy`, and for reading builds with `cephforge manifest list`. The provider guides
explain how to create the inputs of a run; the
configurations themselves are the [topologies](../topologies/README.md), the
[OS configurations](../conf/os/README.md) and the
[provider configurations](../conf/providers/README.md).

## Layout

| Guide | Contents |
| --- | --- |
| [IBM Cloud VPC](ibmc/README.md) | Credentials, VPC platform files, placement and DNS. |
| [OCP Virtualization](ocpvirt/README.md) | Credentials, namespace configs, sizing and quota checks. |
| [Cluster](cluster/README.md) | `cephforge cluster deploy`: build options, bootstrap, registry credentials and validation. |
| [Cluster conf](cluster-conf/README.md) | The file written by `--output-cluster-conf`: format, a sample and the commands to create, re-collect (`provision status`) and destroy a run. |
| [Manifest](manifest/README.md) | `cephforge manifest list`: the qe-ceph-manifest format, filters, and the configuration of the manifest repository and its authentication. |
| [OneCloud](onecloud/README.md) | Credentials, site resources (project, VLAN, image) and OS configurations. |
| [Provision](provision/README.md) | `cephforge provision up` and `destroy`: options, behaviour, exit codes and logging. |

## Related configurations

| Topic | Contents |
| --- | --- |
| [Topologies](../topologies/README.md) | Cluster topology definitions, passed with `--topology`. |
| [OS configurations](../conf/os/README.md) | OS configurations, passed with `--os-conf`. |
| [Provider configurations](../conf/providers/README.md) | Provider settings, e.g. the OCP Virt namespace configs. |

## Adding a guide

- Create a directory named after the provider (as used by `--provider`) or the
  tool with a `README.md`, and add a row to the layout table.
- Keep credential or configuration examples next to the guide (`cred-example.yaml`,
  `config-example.yaml`), with placeholders only; never commit secrets, keys or real
  hostnames.
  The unit tests validate the examples and scan every YAML file below this
  directory for secrets and real hosts.
