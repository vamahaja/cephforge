# Provision

`cephforge provision` manages the systems of the clusters in a cluster
topology on OCP Virt (`--provider ocpvirt`), IBM Cloud VPC
(`--provider ibmc`) or OneCloud (`--provider onecloud`). It creates and
removes systems; it never installs Ceph, which is what
[`cephforge cluster deploy`](../cluster/README.md) adds.

## Commands

| Command | Purpose |
| --- | --- |
| [`provision up`](#up) | Create the systems, install the prerequisites and write the cluster conf. |
| [`provision status`](#status) | Write the cluster conf again for systems that already exist. Changes nothing. |
| [`provision destroy`](#destroy) | Delete the systems and the cloud resources of a run. |
| [`provision datasource`](#datasource) | Import an image into OCP Virt as a CDI `DataSource`. |

## Up

`provision up` creates, for each cluster of the topology, the systems,
connects to them over SSH, reads the data disks of the nodes and prints a
summary with the IP addresses. The systems are written to
`--output-cluster-conf` as a cluster-conf YAML that lists the provisioned
systems.

```
uv run cephforge provision up \
    --topology <topology.yaml> \
    --os-conf <os-conf.yaml> \
    --output-cluster-conf <cluster-conf.yaml> \
    --provider <ocpvirt|ibmc|onecloud> \
    --env <name> \
    [--config <config.yaml>] \
    [--credentials <credentials.yaml>] \
    -c <ocpvirt_namespace=namespace|ibmc_vpc=vpc-name|onecloud_site=site> \
    --ssh-private-key <path-to-private-key>
```

See `uv run cephforge provision up --help` for all options.

- `--config` and `--credentials`: the configuration of the run, resolved as
  described in the [configuration guide](../configuration/README.md).
  Either source must supply the `provider.<name>` section of `--provider`.
  See the examples for [OCP Virtualization](../ocpvirt/cred-example.yaml),
  [IBM Cloud VPC](../ibmc/cred-example.yaml) or
  [OneCloud](../onecloud/cred-example.yaml).
- `--output-cluster-conf`: file to which the generated cluster-conf YAML is
  written (mode 0600; the directory is created). It lists, per cluster, the
  networks, and per node the id, hostname, IP address, roles, the path of
  the private key and the data disks (`volumes`). It is written only when
  the whole run succeeded and never replaces an input file. See
  the [cluster conf guide](../cluster-conf/README.md) for the format, a
  sample and the commands.
- `-c` (long form `--custom-config`) takes one `key=value` per use and is
  repeatable. The keys of each provider are in its guide.
- `-c use_ipv6=true` records and connects to the IPv6 address of the nodes
  where the provider reports one (`up`, `status` and `cluster deploy`).
- `--image`: image of the instances; overrides the image of the OS
  configuration (image name for `ibmc` and `ocpvirt`, positive numeric image
  id for `onecloud`).
- `-c ocpvirt_namespace=<namespace>` selects the namespace config of that
  name, see the [provider configurations](../../conf/providers/README.md)
  for the available namespaces.
- `-c ibmc_vpc=<name>` optionally selects the platform file of that name, see
  the [IBM Cloud VPC guide](../ibmc/README.md).
- `-c onecloud_*=<value>` optionally overrides the site, project, group, VLAN,
  image or resource profile of the OS configuration, see
  the [OneCloud guide](../onecloud/README.md).
- `--env` is the prefix of the instance names; `.` is replaced by
  `-`.
- `--ssh-private-key`: key used to access the systems as `cephuser` (and
  `root`). Its public key (`<private key>.pub`, or `--ssh-pub-key`) is
  authorized for both users through the cloud-init user data. Without it the
  `private_key_path` of the `provider.<name>` section is used.
- `--strict-host-key-checking`: only accept hosts from `known_hosts`. By
  default the host keys of newly created systems are accepted.
- Concurrent SSH work is limited by `CEPHFORGE_CONNECT_CONCURRENCY`
  (default 32).

After the systems are created the tool waits 15 seconds, then connects as
`cephuser` and `root` (with retries and exponential backoff) and adopts the
hostname each system reports. The data disks are read before anything is
deployed on the nodes, as OSDs claim the disks later. OneCloud nodes are
logged in once with the bootstrap key through the system `ssh` client, which
authorizes the regular key (see the [OneCloud guide](../onecloud/README.md)).

### Configuration schema

The sections of the [unified schema](../configuration/README.md#schema)
that `provision` reads:

| Section | Used by |
| --- | --- |
| `provider.ocpvirt`, `provider.ibmc`, `provider.onecloud` | The provider of `--provider`, see the provider guides. |
| `subscription-manager.cdn`, `subscription-manager.stage` | OS prerequisites, see below. |
| `repositories.local.<os>` | Local mirror repositories, see below. |
| `artifactory.token` | [`provision datasource`](#datasource) with an Artifactory URL. |

### Prerequisites

After SSH connects, `provision up` runs OS/host prerequisite setup on the
nodes: waits for the first boot to finish, raises SSHd `MaxSessions` to
`150`, configures OS repositories, upgrades OS packages, installs all
required non-Ceph-repo RPMs (plus client-only packages `attr`, `gcc` and
`crefi` on `client` nodes), ensures the `netem` qdisc is loaded, and
configures `chronyd`, `iptables`, optional FIPS / `firewalld` and coredump
collection. Ceph repository and container image configuration happen in a
later stage.

The OS key (for example `rhel-9` or `rhel-10`) is derived from `--os-conf`
(`id` and `version_id`, both required). RHEL 9 and RHEL 10 are the
supported and tested guests; the subscription-manager steps run only for
`id: rhel`, and another `id` uses the local mirrors of its OS key.

The first boot is complete once the cloud-init of the OS configuration (or
the OneCloud bootstrap) created `/ceph-qa-ready`. Images that never create
that marker do not hold the run up: the wait ends as soon as cloud-init is
no longer running and a warning is logged.

| Option | Default | Description |
| --- | --- | --- |
| `--repo-mode` | `auto` | OS repo/subscription mode: `auto`, `cdn`, `stage` or `local`. |
| `--os-upgrade` | `true` | Run `dnf -y upgrade` (`yes\|no\|0\|1\|true\|false`). |
| `--enable-fips` | `false` | Enable FIPS mode, reboot and verify (`yes\|no\|0\|1\|true\|false`). |
| `--enable-firewall` | `false` | Start `firewalld` and verify active (`yes\|no\|0\|1\|true\|false`). |

Optional subscription-manager (`subscription-manager.cdn`,
`subscription-manager.stage`) and local mirror (`repositories.local.<os>`)
entries are read from the
[resolved configuration](../configuration/README.md) alongside the
provider section. Subscription and local repository lists are configured
under `repos` (`cdn`, `stage`, `local`) in `--os-conf` and can be
overridden with `-c repos_cdn=<r1,r2>`, `-c repos_stage=<r1,r2>` or
`-c repos_local=<u1,u2>`. In `auto` mode a RHEL node is registered with
the subscription credentials when they are configured; every OS falls back
to the local mirrors of its OS key. With `cdn` or `stage` the subscription
release is only pinned when `version_id` names an exact minor version
(`9.8`), not for a major version alone (`9`).

#### Optional prerequisite credentials example

```yaml
# Provider section (see the provider guides above)
# provider:
#   ...

# Optional: subscription-manager credentials (--repo-mode cdn or auto)
subscription-manager:
  cdn:
    username: "example-rhsm-user"
    password: "example-password-replace-me"
    # serverurl: "https://subscription.example.invalid/subscription"
    # baseurl: "https://cdn.example.invalid"
  # Optional: fallback credentials (--repo-mode stage or auto)
  stage:
    username: "example-stage-user"
    password: "example-password-replace-me"
    # serverurl: "https://subscription.stage.example.invalid/subscription"
    # baseurl: "https://cdn.stage.example.invalid"

# Optional: local mirror repos (--repo-mode local or auto fallback)
repositories:
  local:
    rhel-9:
      - "https://mirror.example.invalid/rhel-9/baseos.repo"
    rhel-10:
      - "https://mirror.example.invalid/rhel-10/baseos.repo"
```

The `registries` section (registry credentials) is used by
[`cluster deploy`](../cluster/README.md#registry-credentials), not by
`provision up`.

Systems that were created are NOT deleted when a run fails or is
interrupted; the summary and the log file list them so they can be removed
manually or via `cephforge provision destroy`.

## Status

`cephforge provision status` finds the systems of an earlier
`provision up` by name and writes the cluster conf again. It creates,
changes and deletes nothing, so it is the way to recover a cluster conf
that was lost or never written because `up` was interrupted after the
systems were created.

```
uv run cephforge provision status \
    --topology <topology.yaml> \
    --provider <ocpvirt|ibmc|onecloud> \
    --output-cluster-conf <cluster-conf.yaml> \
    --env <name> \
    [--config <config.yaml>] \
    [--credentials <credentials.yaml>] \
    [--run-id <id>] \
    [--ssh-private-key <path-to-private-key>] \
    -c <ocpvirt_namespace=namespace|ibmc_vpc=vpc-name|onecloud_site=site>
```

- The topology, provider, `--env` and `-c` values must be the ones of the
  `provision up` run; they are how the systems are found.
- `--run-id`: run id of the systems, printed in the summary of `up`.
  Needed when the systems of several runs exist for the same topology and
  env.
- `--ssh-private-key` and `--strict-host-key-checking` behave as under
  [Up](#up); the nodes are connected to in order to read their hostnames
  and data disks.
- `--config` and `--credentials` resolve as described under [Up](#up).
- `provision status` does not install prerequisites, so it takes none of
  the `--repo-mode`, `--os-upgrade`, `--enable-fips` or `--enable-firewall`
  options.

The exit codes are the ones listed [below](#exit-codes).

## Destroy

`cephforge provision destroy` tears down and deletes the cloud resources
(VirtualMachines, DataVolumes, secrets on OCP Virt; instances, DNS records on
IBM Cloud; clusters and VMs on OneCloud) created for a given topology and
environment prefix:

```
uv run cephforge provision destroy \
    --topology <topology.yaml> \
    --provider <ocpvirt|ibmc|onecloud> \
    --env <name> \
    [--config <config.yaml>] \
    [--credentials <credentials.yaml>] \
    -c <ocpvirt_namespace=namespace|ibmc_vpc=vpc-name|onecloud_site=site> \
    [--dry-run]
```

Use `--dry-run` to discover and preview matching resources without
deleting them. `--config` and `--credentials` resolve as described under
[Up](#up). No `--os-conf` and no `--output-cluster-conf` are needed.

## Datasource

`cephforge provision datasource` (alias `ds`) imports a QCOW2 or ISO image
from a URL into OCP Virt as a snapshot-backed CDI `DataSource`
(`--provider ocpvirt` only, the default). See the
[OCP Virtualization guide](../ocpvirt/README.md#importing-images-as-datasources).

```
uv run cephforge provision datasource \
    --source-url <https://host/image.qcow2|image.iso> \
    --name <datasource-name> \
    [--config <config.yaml>] \
    [--credentials <credentials.yaml>] \
    -c ocpvirt_namespace=<namespace> \
    [-c storage_class=<name>]
```

`--config` and `--credentials` resolve as described under [Up](#up). The exit
codes are listed below.

## Exit codes

The same codes apply to every `provision` command.

| Code | Meaning |
| --- | --- |
| 0 | The command succeeded: for `up` and `status` every system is reachable over SSH and the cluster conf was written. |
| 1 | The run failed. |
| 2 | Usage or validation error. |
| 130 | Interrupted (Ctrl-C). |

## Logging

Each run has a run directory (`<tmp>/cephforge-run-<run id>` or
`--log-dir`, mode 0700) holding the log file (mode 0600). Secrets are
masked in the log. Use `--log-level` and `--disable-console-log` to
control the logging.

## Related

- [Configuration](../configuration/README.md): the schema and how
  `--config` and `--credentials` resolve.
- [Cluster](../cluster/README.md): the same run, continued with Ceph.
- [Cluster conf](../cluster-conf/README.md): the file that is written.
- [Topologies](../../topologies/README.md), [OS
  configurations](../../conf/os/README.md) and [provider
  configurations](../../conf/providers/README.md): the inputs.
