# Provision

`cephforge provision up` provisions the systems of the clusters in a cluster
topology on OCP Virt (`--provider ocpvirt`), IBM Cloud VPC (`--provider ibmc`)
or OneCloud (`--provider onecloud`). For each cluster it creates the systems,
connects to them over SSH, reads the data disks of the nodes and prints a
summary with the IP addresses. The systems are written to
`--output-cluster-conf` as a cluster-conf YAML that lists the provisioned
systems.

## Up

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

- `--config`: base configuration file. Without it the `CEPHFORGE_CONFIG`
  environment variable is used, then `~/.cephforge.yaml` if it exists; without
  any of them the base configuration is empty. A path given with `--config` or
  `CEPHFORGE_CONFIG` must exist.
- `--credentials`: optional credentials file in the same schema. Its sections
  are deep-merged over the base configuration and override it. Either source
  must supply the `provider.<name>` section of `--provider`. See the examples
  for [OCP Virtualization](../ocpvirt/cred-example.yaml),
  [IBM Cloud VPC](../ibmc/cred-example.yaml) or
  [OneCloud](../onecloud/cred-example.yaml).
- `--output-cluster-conf`: file to which the generated cluster-conf YAML is written
  (mode 0600; the directory is created). It lists, per cluster, the networks,
  and per node the id, hostname, IP address, roles, the path of the private
  key and the data disks (`volumes`). It is written only when the whole run
  succeeded and never replaces an input file. See
  the [cluster conf guide](../cluster-conf/README.md) for the format, a sample
  and the commands.
- `-c use_ipv6=true` records and connects to the IPv6 address of the nodes
  where the provider reports one (`up` and `status`).
- `--image`: image of the instances; overrides the image of the OS
  configuration (image name for `ibmc` and `ocpvirt`, positive numeric image
  id for `onecloud`).
- `-c ocpvirt_namespace=<namespace>` selects the namespace config of that name,
  see the [provider configurations](../../conf/providers/README.md) for the available namespaces.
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

`--config`, `CEPHFORGE_CONFIG`, `~/.cephforge.yaml` and `--credentials` all use
the same top-level schema; the legacy `globals.<provider>-credentials`,
`cdn_credentials` and `repo.local` formats are rejected.

| Section | Used by |
| --- | --- |
| `provider.ocpvirt`, `provider.ibmc`, `provider.onecloud` | The provider of `--provider`, see the provider guides. |
| `subscription-manager.cdn`, `subscription-manager.stage` | OS prerequisites, see below. |
| `repositories.local.<os>` | Local mirror repositories, see below. |
| `manifest` | `cephforge manifest list`, see the [manifest guide](../manifest/README.md). |

### Prerequisites

After SSH connects, `provision up` runs OS/host prerequisite setup on
RHEL 9 / 10, CentOS Stream 9 and Rocky 10 nodes: waits for the first boot to
finish, raises SSHd `MaxSessions` to `150`, configures OS repositories,
upgrades OS packages, installs all required non-Ceph-repo RPMs (plus
client-only packages `attr`, `gcc` and `crefi` on `client` nodes), ensures the
`netem` qdisc is loaded, and configures `chronyd`, `iptables`, optional FIPS /
`firewalld` and coredump collection. The OS key (for example `rhel-9` or
`rhel-10`) is derived from `--os-conf` (`id` and `version_id`, both required). Ceph repository and container image
configuration happen in a later stage.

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
entries are read from the resolved configuration (`--config` /
`CEPHFORGE_CONFIG` / `~/.cephforge.yaml`, overlaid by `--credentials`)
alongside the provider section. Subscription and local repository lists
are configured under `repos` (`cdn`, `stage`, `local`) in `--os-conf` and can
be overridden with `-c repos_cdn=<r1,r2>`, `-c repos_stage=<r1,r2>` or
`-c repos_local=<u1,u2>`. In `auto` mode a RHEL node is registered with the
subscription credentials when they are configured; every OS falls back to the
local mirrors of its OS key. With `cdn` or `stage` the subscription release is
only pinned when `version_id` names an exact minor version (`9.8`), not for a
major version alone (`9`).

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

Systems that were created are NOT deleted when a run fails or is interrupted;
the summary and the log file list them so they can be removed manually or via
`cephforge provision destroy`.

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

Use `--dry-run` to discover and preview matching resources without deleting them.
`--config` and `--credentials` resolve as described under [Up](#up).

## Datasource

`cephforge provision datasource` (alias `ds`) imports a QCOW2 or ISO image from
a URL into OCP Virt as a snapshot-backed CDI `DataSource` (`--provider ocpvirt`
only, the default). See the [OCP Virtualization guide](../ocpvirt/README.md#importing-images-as-datasources).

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

| Code | Meaning |
| --- | --- |
| 0 | All systems were created, are reachable over SSH and the cluster-conf was written. |
| 1 | The run failed. |
| 2 | Usage or validation error. |
| 130 | Interrupted (Ctrl-C). |

## Logging

Each run has a run directory (`<tmp>/cephforge-run-<run id>` or `--log-dir`,
mode 0700) holding the log file (mode 0600). Secrets are masked in the log.
Use `--log-level` and `--disable-console-log` to control the logging.
