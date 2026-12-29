# Cluster topologies

Cluster topology configurations used for testing, passed to
`cephforge provision up` and `cephforge cluster deploy` with `--topology`:

```
uv run cephforge provision up --topology topologies/<component>/<file>.yaml \
  --provider <ibmc|ocpvirt|onecloud> --output-cluster-conf <cluster-conf.yaml>
```

`cephforge cluster deploy` takes the same option and additionally reads the
`ceph.bootstrap` and `ceph.config` sections described below.

## Layout

Cluster topologies are grouped in one directory per component:

| Group | Contents |
| --- | --- |
| [Minimal](minimal/) | Smallest clusters that cover the basic daemons. |
| [Multisite](multisite/) | Several clusters (sites) in one configuration. |
| [OneCloud](onecloud/) | Clusters for OneCloud. |

## Format

```yaml
apiVersion: cephforge.io/v1alpha1
kind: Topology
metadata:
  name: example
  description: >-
    Short description of the topology.
  labels:
    component: minimal
    tier: smoke
  annotations:
    owner: ceph-qe
  providers:
    - ibmc
    - ocpvirt
    - onecloud

spec:
  defaults:
    ttl-hours: 8
    tags:
      managed-by: cephforge

  ceph-cluster:
    - name: ceph
      labels:
        cluster: single
      ceph:
        deployment-tool: cephadm
        osd-spec: explicit-devices
        bootstrap:               # used by `cephforge cluster deploy`
          installer: node1
          mon-ip: node1
          ssl-dashboard-port: 8443
          initial-dashboard-user: admin
          config:
            global:
              osd_pool_default_size: 2
        config:                  # `ceph config set` after the bootstrap
          - {who: global, name: mon_allow_pool_delete, value: true}
      nodes:
        node1:
          role: [_admin, installer, mon, mgr]
        node2:
          role: [mon, osd]
          no-of-volumes: 3   # extra data disks
          disk-size: 20      # GB per disk
```

- `apiVersion` is `cephforge.io/v1alpha1` and `kind` is `Topology`.
- `metadata.name` is required. `description`, `labels`, `annotations` and
  `providers` (list of supported providers) are optional.
- `spec.defaults` holds optional `ttl-hours` and `tags`.
- `spec.ceph-cluster` is a non-empty list of cluster mappings. A multisite
  setup has more than one entry, one per site, each with a unique `name`;
  node ids only need to be unique within a site.
- `vm-conf` (optional, per cluster) is the path of an OS configuration used
  for the nodes of that cluster instead of `--os-conf`. `--image` and the
  SSH public key are applied to it as well.
- Nodes are defined under `nodes` as `nodeN` keys (`node1`, `node2`, ...).
- `role` is a string or a list of strings.
- `no-of-volumes` and `disk-size` add data disks to a node.
- Images are not part of a cluster definition; they are configured
  separately in OS configurations.
- `ceph.bootstrap` (optional) holds the bootstrap options of `cephforge cluster
  deploy` for the cluster: `installer` (node key; default: the node with the
  `installer` role, else the first `mon`), `mon-ip` (node key; the address of
  the first monitor, it must be the installer because `cephadm bootstrap`
  runs there and defaults to it), `fsid` (any UUID form, normalized),
  `skip-dashboard`, `skip-monitoring-stack`, `orphan-initial-daemons`,
  `ssl-dashboard-port`, `initial-dashboard-user` and `config` (sections of
  options written to the file of `cephadm bootstrap --config`). Other keys are
  rejected.
- `ceph.config` (optional) is a list of `{who, name, value}` settings applied
  with `ceph config set` after the bootstrap.
- A topology is build- and platform-agnostic so one file works with any
  release and provider: it has no flavor, release, repository, image,
  registry, OS, network address or password. `cluster deploy` takes those from
  its options (`--flavor`, `--release`, `--build`, `--ceph-repo-url`,
  `--ceph-base-image`, `-c`) and the configuration. A `-c` value
  (`skip_dashboard`, `ssl_dashboard_port`, `initial_dashboard_user`, ...) wins
  over the topology for every cluster of the run. Only use options in
  `config` that exist in every release the topology is used with.
- `provision up` does not use `ceph.bootstrap` and `ceph.config`, but it
  validates them.

## Available clusters

| File | Nodes | Layout |
| --- | --- | --- |
| [`minimal/4node-3mon-2osd-1client.yaml`](minimal/4node-3mon-2osd-1client.yaml) | 4 | node1 `_admin`, `installer`, `mon`, `mgr`; node2 `mon`, `mgr`, `osd` (3 x 20 GB); node3 `mon`, `osd` (3 x 20 GB); node4 `client` |
| [`multisite/2x4node-3mon-2osd-1rgw.yaml`](multisite/2x4node-3mon-2osd-1rgw.yaml) | 2 sites x 4 | Sites `ceph-pri` and `ceph-sec`, each: node1 `_admin`, `installer`, `mon`, `mgr`; node2 `mon`, `mgr`, `osd` (3 x 20 GB); node3 `mon`, `osd` (3 x 20 GB); node4 `rgw` |
| [`onecloud/6node-2client-cluster.yaml`](onecloud/6node-2client-cluster.yaml) | 8 | node1 `_admin`, `installer`, `mon`, `mgr`, `alertmanager`, `grafana`, `prometheus`; node2 `mon`, `mgr`, `mds`, `nfs`, `rgw`, `alertmanager`; node3 `mon`, `mgr`, `mds`, `rgw`; node4 `mon`, `mds`, `rgw`; node5 `mds`, `rgw`; node6 `mds`, `nfs`, `rgw`; node7, node8 `client`. Nodes 1-6 also `node-exporter` and `crash`. No `osd` role and no data disks |

## Adding a cluster

- Start from [`templates/topologies/topology.yaml`](../templates/topologies/topology.yaml)
  and work through its
  [checklist](../templates/topologies/README.md#checklist-for-a-new-topology).
- Put the file in the directory of its component, creating a new directory
  (and a row in the layout table) for a new component.
- Name the file after its topology, e.g. `4node-3mon-2osd-1client.yaml`.
- Use placeholders only; never commit credentials, keys or real hostnames.
- Add a row to the clusters table above. `tests/unit/test_conf_clusters.py`
  validates every file below this directory, and requires it to be in a
  component directory.
