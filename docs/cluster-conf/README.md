# Cluster conf

`cephforge provision up --output-cluster-conf <path>` writes the
provisioned systems to a cluster-conf YAML file.
[This example file](cluster-conf-example.yaml) shows the file for the
[minimal 4-node topology](../../topologies/minimal/4node-3mon-2osd-1client.yaml).

## Format

| Key | Description |
| --- | --- |
| `apiVersion` | Schema version (`cephforge.io/v1alpha1`). |
| `kind` | Template kind (`ClusterConfig`). |
| `metadata.name` | Run environment name (or run id when unset). |
| `metadata.run-id` | Run identifier. |
| `metadata.provider` | Cloud provider (`ibmc`, `ocpvirt`, `onecloud`). |
| `metadata.env` | Environment name (`--env`). |
| `spec.ceph-cluster[].name` | Cluster name of the topology. One entry per cluster. |
| `spec.ceph-cluster[].networks.public` | Subnets of the nodes of the cluster. |
| `spec.ceph-cluster[].nodes.nodeN.hostname` | Hostname the node reports. |
| `spec.ceph-cluster[].nodes.nodeN.ip` | IP address of the node; IPv4, or the IPv6 address when the run used `-c use_ipv6=true`. |
| `spec.ceph-cluster[].nodes.nodeN.role` | Roles of the node in the topology. |
| `spec.ceph-cluster[].nodes.nodeN.root-private-key` | Path of the SSH private key; never its content. |
| `spec.ceph-cluster[].nodes.nodeN.volumes` | Data disks of the node. Only present for nodes with volumes. |

The file has mode 0600. It is written only when the whole run succeeded and
never replaces an input file. The first line is a comment with the run id,
provider and environment.

## Commands

Prepare the configuration from the example of the provider
([`ocpvirt`](../ocpvirt/cred-example.yaml), [`ibmc`](../ibmc/cred-example.yaml)
or [`onecloud`](../onecloud/cred-example.yaml)) and keep it outside the
repository. The commands below pass it with `--credentials`; it can instead
be the base configuration file, in which case `--credentials` can be left
out (see the [configuration guide](../configuration/README.md)).

Check the options:

```bash
uv run cephforge provision up --help
```

Provision the systems and write the cluster conf. OCP Virt:

```bash
uv run cephforge provision up \
  --provider ocpvirt \
  --credentials ~/cephforge/ocpvirt-cred.yaml \
  -c ocpvirt_namespace=rdu3_ceph_jenkins \
  --env my-run \
  --os-conf conf/os/ocpvirt/rhel-9-latest.yaml \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf ~/cephforge/my-run-cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_ceph \
  --log-dir ~/cephforge/logs
```

IBM Cloud VPC:

```bash
uv run cephforge provision up \
  --provider ibmc \
  --credentials ~/cephforge/ibmc-cred.yaml \
  -c ibmc_vpc=vpc-cephci \
  --env my-run \
  --os-conf conf/os/ibmc/rhel-9-latest.yaml \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf ~/cephforge/my-run-cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_ceph
```

OneCloud:

```bash
uv run cephforge provision up \
  --provider onecloud \
  --credentials ~/cephforge/onecloud-cred.yaml \
  -c onecloud_site=<site> \
  --env my-run \
  --os-conf conf/os/onecloud/rhel-9.8-server-x86_64-medium.yaml \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf ~/cephforge/my-run-cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_onecloud
```

Check the result:

```bash
echo $?                                          # 0 when the run succeeded
ls -l ~/cephforge/my-run-cluster-conf.yaml     # mode -rw-------
python3 -c "import yaml, sys; print(yaml.safe_load(open(sys.argv[1]))['spec']['ceph-cluster'][0]['name'])" \
  ~/cephforge/my-run-cluster-conf.yaml
```

Log in to a node (the `ip` and `root-private-key` values are in the file):

```bash
ssh -i <root-private-key> root@<ip>
```

Write the cluster conf again for systems that already exist (for example when
the file was lost or `up` was interrupted after the systems were created).
`provision status` takes the same parameters as `up` and `destroy`, finds the
systems by name and changes nothing. Pass `--run-id` (printed in the summary
of `up`) when the systems of several runs exist for the same topology and env:

```bash
uv run cephforge provision status \
  --provider ocpvirt \
  --credentials ~/cephforge/ocpvirt-cred.yaml \
  -c ocpvirt_namespace=rdu3_ceph_jenkins \
  --env my-run \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf ~/cephforge/my-run-cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_ceph \
  [--run-id <id>]
```

For `ibmc` use `-c ibmc_vpc=vpc-cephci` and for `onecloud`
`-c onecloud_site=<site>`; the other options are the same.

Remove the systems when they are no longer needed. Preview first with
`--dry-run`:

```bash
uv run cephforge provision destroy \
  --provider ocpvirt \
  --credentials ~/cephforge/ocpvirt-cred.yaml \
  -c ocpvirt_namespace=rdu3_ceph_jenkins \
  --env my-run \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --dry-run
```

Run the same command without `--dry-run` to delete them.

## Related

- [Provision](../provision/README.md): the commands that write the file.
- [Cluster](../cluster/README.md): provisioning and Ceph in one run.
