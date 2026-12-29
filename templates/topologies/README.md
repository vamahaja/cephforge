# Topology templates

Templates for the cluster topologies under `topologies/`, passed to
`cephforge provision up` and `cephforge cluster deploy` with `--topology`.

| Template | Produces |
| --- | --- |
| [topology.yaml](topology.yaml) | `topologies/<component>/<name>.yaml` |

The format and every key are documented in the
[topologies README](../../topologies/README.md); this template is the
skeleton, that page is the reference.

## Rules for every topology

1. **Build- and platform-agnostic.** A topology never holds a flavor,
   release, repository, image, registry, OS, network address or password,
   so that one file works with any release and any provider. Those come
   from the options of the run (`--flavor`, `--release`, `--build`,
   `--ceph-repo-url`, `--ceph-base-image`, `-c`) and the configuration.
2. **`apiVersion: cephforge.io/v1alpha1` and `kind: Topology`**, with a
   `metadata.name`.
3. **Node keys are `node1`, `node2`, ...** and an explicit `id` must equal
   its key. `no-of-volumes` needs `disk-size`.
4. **`ceph.bootstrap` takes allowlisted keys only** (`installer`,
   `mon-ip`, `fsid`, `skip-dashboard`, `skip-monitoring-stack`,
   `orphan-initial-daemons`, `ssl-dashboard-port`,
   `initial-dashboard-user`, `config`); any other key is rejected.
   `installer` and `mon-ip` must name nodes of the same cluster, and
   `cephadm bootstrap` runs on the installer, so they are the same node.
   Only use `config` options that exist in every release the topology is
   used with.
5. **One entry per cluster** in `spec.ceph-cluster`, each with a unique
   `name`; node ids only need to be unique within a cluster.
6. **Placeholders only**; never a real hostname, address, key or
   password.

## Checklist for a new topology

- [ ] Copied [topology.yaml](topology.yaml) to
      `topologies/<component>/<name>.yaml`, creating the component
      directory if it is new. A file directly under `topologies/` is
      rejected.
- [ ] Named the file after its topology, e.g.
      `4node-3mon-2osd-1client.yaml`.
- [ ] Removed the commented-out keys that the topology does not use.
- [ ] Listed in `metadata.providers` only the providers it works on.
- [ ] Added a row to the "Available clusters" table of the
      [topologies README](../../topologies/README.md#available-clusters),
      and a row to its layout table if the component directory is new.
- [ ] Ran `uv run pytest tests/unit/test_conf_clusters.py`, which
      validates every file below `topologies/` against each declared
      provider.
