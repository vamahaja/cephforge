# Cluster topologies

Cluster topology configurations used for testing, passed to `cephforge provision up` with
`--topology`:

```
uv run cephforge provision up --topology topologies/<component>/<file>.yaml \
  --provider <ibmc|ocpvirt|onecloud> --output-cluster-conf <cluster-conf.yaml>
```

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
- Nodes are defined under `nodes` as `nodeN` keys (`node1`, `node2`, ...).
- `role` is a string or a list of strings.
- `no-of-volumes` and `disk-size` add data disks to a node.
- Images are not part of a cluster definition; they are configured separately in OS configurations.

## Available clusters

| File | Nodes | Layout |
| --- | --- | --- |
| [`minimal/4node-3mon-2osd-1client.yaml`](minimal/4node-3mon-2osd-1client.yaml) | 4 | node1 `_admin`, `installer`, `mon`, `mgr`; node2 `mon`, `mgr`, `osd` (3 x 20 GB); node3 `mon`, `osd` (3 x 20 GB); node4 `client` |
| [`multisite/2x4node-3mon-2osd-1rgw.yaml`](multisite/2x4node-3mon-2osd-1rgw.yaml) | 2 sites x 4 | Sites `ceph-pri` and `ceph-sec`, each: node1 `_admin`, `installer`, `mon`, `mgr`; node2 `mon`, `mgr`, `osd` (3 x 20 GB); node3 `mon`, `osd` (3 x 20 GB); node4 `rgw` |
| [`onecloud/6node-2client-cluster.yaml`](onecloud/6node-2client-cluster.yaml) | 8 | node1 `_admin`, `installer`, `mon`, `mgr`, monitoring (`alertmanager`, `grafana`, `prometheus`); node2 `mon`, `mgr`, `mds`, `nfs`, `rgw`; node3 `mon`, `mgr`, `mds`, `rgw`; node4 `mon`, `mds`, `rgw`; node5 `mds`, `rgw`; node6 `mds`, `nfs`, `rgw`; node7, node8 `client`. No data disks (OSDs use all available devices) |

## Adding a cluster

- Put the file in the directory of its component, creating a new directory
  (and a row in the layout table) for a new component.
- Name the file after its topology, e.g. `4node-3mon-2osd-1client.yaml`.
- Use placeholders only; never commit credentials, keys or real hostnames.
- Add a row to the clusters table above. `tests/unit/test_conf_clusters.py`
  validates every file below this directory, and requires it to be in a
  component directory.
