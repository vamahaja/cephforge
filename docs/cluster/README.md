# Cluster

`cephforge cluster deploy` creates the systems of a cluster topology, installs
the prerequisites and bootstraps and validates every Ceph cluster with
`cephadm`. It does what `provision up` does, then continues with Ceph.

```
uv run cephforge cluster deploy \
    --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
    --provider <ibmc|ocpvirt|onecloud> \
    --os-conf conf/os/<provider>/<file>.yaml \
    --env <name> \
    --output-cluster-conf <cluster-conf.yaml> \
    --flavor redhat --release 9.1 --build latest \
    [-c cluster_network=<cidr>] [-c initial_dashboard_password=<password>]
```

All options of [`provision up`](../provision/README.md) are accepted, plus the
build options below.

## What it does

1. Validates every input before a system is created: the arguments, the
   topology, the `-c` values and the build. A problem ends the run with exit
   code 2 and nothing is created.
2. Resolves the build (repository URL and Ceph base image).
3. Provisions the systems and installs the prerequisites (as `provision up`)
   and writes the cluster-conf.
4. For each cluster of the topology:
   - adds the Ceph repository on every node and installs `cephadm` on the
     installer node;
   - runs `podman login` on every node when the `registries` section has
     credentials for the registry of the Ceph image;
   - runs `cephadm bootstrap` on the installer node;
   - sets the dashboard password of `-c initial_dashboard_password`, if given:
     `cephadm bootstrap` only accepts it on its command line, where the
     process list of the node would show it, so the bootstrap creates the user
     with a generated password and the password is then set from a file that
     only root can read (removed afterwards);
   - authorizes the cephadm key for root on the other nodes and copies
     `ceph.conf`, the admin keyring and `ceph.pub` to them;
   - applies the images of the build, the public network and `ceph.config` of
     the topology with `ceph config set`;
   - validates the cluster (see below).

Systems are never deleted, also not when a step fails: the message lists the
run id, the environment, the cluster-conf and the log file. Use
`cephforge provision destroy` to remove them.

## Build options

| Option | Meaning |
| --- | --- |
| `--flavor` | `community`, `redhat` or `ibm` (default `redhat`). |
| `--release` | Release of the [manifest](../manifest/README.md), for example `9.1`. |
| `--build` | Build of the release; `latest` selects the nightly builds. |
| `--datacenter` | Datacenter whose repository is used (default `default`). |
| `--ceph-repo-url` | https URL of the Ceph repository; overrides the manifest. |
| `--ceph-base-image` | Ceph container image; overrides the manifest. |

`--release` and `--build` are required unless both `--ceph-repo-url` and
`--ceph-base-image` are given; then the manifest is not read. The manifest
record is selected with the flavor, the release, the build and the OS of
`--os-conf`; with `--ceph-repo-url` the OS and datacenter do not select the
record, as the repository is given. The manifest repository, ref and token come
from the merged `--config` and `--credentials`. Exactly one record must
match; with none or several the run ends with exit code 2 and lists the
`release/build` values found (see
`cephforge manifest list`). The other images of the record are applied with
`ceph config set mgr mgr/cephadm/container_image_<service>`, except for
`released` builds, which use the default images of the release.

## Topology

The topology is build- and platform-agnostic. Its `ceph.bootstrap` and
`ceph.config` sections hold the defaults of a cluster, see the
[topologies](../../topologies/README.md#format). They never
hold images, repositories, networks or passwords.

## Custom values (`-c key=value`)

The values apply to every cluster of the run and win over the topology, which
wins over the built-in default.

| Key | Meaning |
| --- | --- |
| `cluster_network` | Cluster network (CIDR), `--cluster-network` of cephadm. |
| `initial_dashboard_password` | Dashboard password; only accepted here. |
| `initial_dashboard_user` | Dashboard user. |
| `ssl_dashboard_port` | Dashboard port. |
| `skip_dashboard`, `skip_monitoring_stack`, `orphan_initial_daemons` | `true` or `false`. |
| `fsid` | Cluster id (UUID); single-cluster topologies only. |
| `bootstrap_registry` | Registry host to log in to instead of the host of the Ceph image. |
| `<service>_image` | Image of a cephadm service, for example `grafana_image`. |

The public network is the subnet of the nodes. The dashboard password is never
printed or logged. Secrets (the dashboard and registry passwords, the admin
keyring copied to the other nodes) are sent to the nodes on the standard input
of a command and never in a command line.

## Registry credentials

Registries that need a login are configured in the `registries` section of
the [configuration](../configuration/README.md). The key is the registry
host of the image:

```yaml
registries:
  registry.example.invalid:
    username: "example-user"
    password: "example-password-replace-me"
```

The password is passed to `podman login` on stdin. Without an entry for the
host the images are pulled anonymously.

## Validation

After the bootstrap the command checks, retrying for about a minute, that:

- `ceph.conf` and the admin keyring exist on every node and
  `/var/log/ceph/cephadm.log` on the installer node;
- `ceph orch ls` lists `mon`, `mgr`, `crash` and, unless skipped, the
  monitoring stack (nothing is expected with `orphan_initial_daemons`);
- the fsid is the requested one, if any;
- the dashboard is served on the requested port and its user exists (checked
  with the Ceph CLI, no TLS connection is made).

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | The clusters are deployed and validated. |
| 1 | A step failed; the systems are kept. |
| 2 | Usage or validation error; nothing was created. |
| 130 | Interrupted; the systems are kept. |

## Related

- [Provision](../provision/README.md): the provisioning options this
  command inherits.
- [Configuration](../configuration/README.md): the `registries` section
  and how the files resolve.
- [Manifest](../manifest/README.md): the builds `--release` and `--build`
  select.
- [Topologies](../../topologies/README.md): `ceph.bootstrap` and
  `ceph.config`.
