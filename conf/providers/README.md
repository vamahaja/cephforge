# Provider configurations

Non-secret settings of the providers, used together with the
[configuration](../../docs/configuration/README.md) of
`cephforge provision` and `cephforge cluster deploy`. The `ocpvirt` and
`ibmc` files hold the real settings of the test clouds:

```
uv run cephforge provision up --topology topologies/<component>/<file>.yaml \
  --provider ocpvirt \
  --os-conf conf/os/ocpvirt/<file>.yaml \
  --output-cluster-conf <cluster-conf.yaml> \
  --credentials <your copy of docs/ocpvirt/cred-example.yaml> \
  --env <name> \
  -c ocpvirt_namespace=<file name without .yaml>
```

See the [OCP Virtualization](../../docs/ocpvirt/README.md) and
[IBM Cloud VPC](../../docs/ibmc/README.md) guides for how to create these
configurations. OneCloud has no cloud configuration files: its site, project
and image come from the OS configuration, see
the [OneCloud guide](../../docs/onecloud/README.md).

## Layout

Provider configurations are grouped in one directory per provider:

| Provider | Contents |
| --- | --- |
| [IBM Cloud VPC](ibmc/) | IBM Cloud VPC platform files (`vpc-*.yaml`, `ci-vpc-01.yaml`), selected with `-c ibmc_vpc=<name>`. |
| [OCP Virtualization](ocpvirt/) | OCP Virtualization namespace configurations. |

## Format

```yaml
server: https://api.example.invalid:6443
namespace: ceph-ci--runtime-int
storage_class: rh-restricted-nfs
network: ceph-public
subnet: 192.168.0.0/20
root_disk_size: 80Gi
datasources:
  rhel9: datasource://openshift-virtualization-os-images/rhel9
access_modes:
  - ReadWriteMany
```

- `ocpvirt`: the file is selected with `-c ocpvirt_namespace=<name>`, where
  `<name>` is the file name without `.yaml`.
- `server` is an `https://` URL; `namespace` and `storage_class` are required.
- `network` is a Multus network name, or `default` for pod networking.
- `subnet` is a hint used when the guest subnet cannot be derived.
- `root_disk_size` defaults to `80Gi`; `access_modes` defaults to
  `ReadWriteOnce`.
- `datasources` maps the short image names of the OS configurations
  (`datasource://rhel9`) to full datasource URLs.
- The credentials (token, CA) belong in the configuration file, not here.
  Keys of `provider.<name>` override the same keys of this file.
- Validation failures never include the file content in the message.

### ibmc

```yaml
vpc_name: "vpc-cephci"
service_url: "https://eu-de.iaas.cloud.ibm.com/v1"
dns_zone_name: "qe.ceph.lab"
datacenters:
  - eu-de-1
networks:
  eu-de-1: sn-cephci-eu-de-1
security_group: "sg-cephci"
private_key: ci-user-rsa-fips
profile: bx2-2x8
```

- The file is selected with `-c ibmc_vpc=<name>`, where `<name>` is the file
  name without `.yaml`.
- One datacenter is picked per run; `networks` holds the subnet of each.
- `subnet_catalog` and `zone_aliases` place nodes with a `location`, see
  `vpc-scale-tokyo.yaml`.
- Every key is optional; see the
  [IBM Cloud VPC guide](../../docs/ibmc/README.md).

## Available provider configurations

| File | Provider | Tenant namespace or VPC |
| --- | --- | --- |
| [`ibmc/ci-vpc-01.yaml`](ibmc/ci-vpc-01.yaml) | `ibmc` | `ci-vpc-01`, `au-syd` (general-purpose volumes) |
| [`ibmc/vpc-block.yaml`](ibmc/vpc-block.yaml) | `ibmc` | `vpc-block`, `eu-de` |
| [`ibmc/vpc-cephci.yaml`](ibmc/vpc-cephci.yaml) | `ibmc` | `vpc-cephci`, `eu-de` |
| [`ibmc/vpc-cephfs.yaml`](ibmc/vpc-cephfs.yaml) | `ibmc` | `vpc-cephfs`, `eu-de` |
| [`ibmc/vpc-dmfg.yaml`](ibmc/vpc-dmfg.yaml) | `ibmc` | `vpc-dmfg`, `eu-de` |
| [`ibmc/vpc-nfsg.yaml`](ibmc/vpc-nfsg.yaml) | `ibmc` | `vpc-nfsg`, `eu-de` |
| [`ibmc/vpc-rgw.yaml`](ibmc/vpc-rgw.yaml) | `ibmc` | `vpc-rgw`, `eu-de` |
| [`ibmc/vpc-scale-tokyo.yaml`](ibmc/vpc-scale-tokyo.yaml) | `ibmc` | `vpc-scale-tokyo`, `jp-tok` (`bxf-2x8`, rack subnets, `zone_aliases`) |
| [`ocpvirt/rdu3_ceph_ci.yaml`](ocpvirt/rdu3_ceph_ci.yaml) | `ocpvirt` | `ceph-ci--runtime-int` |
| [`ocpvirt/rdu3_ceph_core.yaml`](ocpvirt/rdu3_ceph_core.yaml) | `ocpvirt` | `ceph-core--runtime-int` |
| [`ocpvirt/rdu3_ceph_jenkins.yaml`](ocpvirt/rdu3_ceph_jenkins.yaml) | `ocpvirt` | `ceph-jenkins--runtime-int` |
| [`ocpvirt/rdu3_ceph_perf.yaml`](ocpvirt/rdu3_ceph_perf.yaml) | `ocpvirt` | `ceph-perf--runtime-int` |
| [`ocpvirt/rdu3_ceph_sys_test.yaml`](ocpvirt/rdu3_ceph_sys_test.yaml) | `ocpvirt` | `ceph-sys-test--runtime-int` (65Gi root disk) |
| [`ocpvirt/rdu3_ceph_teuthology.yaml`](ocpvirt/rdu3_ceph_teuthology.yaml) | `ocpvirt` | `ceph-teuthology--runtime-int` (`ReadWriteMany`) |

## Adding a provider configuration

- Add the file to the directory of its provider, creating a new directory (and
  a row in the layout table) for a new provider.
- Name the file after the namespace or VPC it configures.
- Only the datasources used by the OS configurations in
  `conf/os/<provider>/` are kept.
- Never commit tokens, keys or passwords; they belong in the credentials file.
- Add a row to the table above. `tests/unit/test_conf_examples.py`
  validates every file of `ocpvirt/` and `ibmc/` against the OS
  configurations and the provider validation.
