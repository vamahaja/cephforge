# OCP Virtualization (KubeVirt)

`cephforge provision up --provider ocpvirt` creates the systems of a cluster
topology on **OpenShift Virtualization**, connects to them over SSH and
writes a cluster conf. The VMs are created through the Kubernetes API
(KubeVirt + CDI); the compute sizing uses the cluster
**VirtualMachineClusterInstancetype** profiles.

## Configuration overview

Four inputs are used: the cluster topology, the authentication, the tenant
settings and the guest image with its cloud-init:

| Input | Purpose |
| --- | --- |
| `--topology` | Nodes, roles and data disks ([topologies](../../topologies/README.md)) |
| `--config` / `--credentials` | API authentication only, in the `provider.ocpvirt` section ([example file](cred-example.yaml)) |
| `-c ocpvirt_namespace=<name>` | API server, namespace, storage, network, datasources and root disk size ([provider configurations](../../conf/providers/README.md)) |
| `--os-conf` | OS image alias and cloud-init ([OS configurations](../../conf/os/README.md)) |
| `--output-cluster-conf` | File to which the generated cluster-conf is written |

The value of `ocpvirt_namespace` must match the name of a
[namespace config](#namespace-config) (the file name without `.yaml`).

## Credentials (`provider.ocpvirt`)

The authentication is the `provider.ocpvirt` section of the configuration,
resolved as described in the
[configuration guide](../configuration/README.md). Copy the
[example file](cred-example.yaml), fill in the secrets and keep your copy
outside the repository.

```yaml
provider:
  ocpvirt:
    token: "<service-account-bearer-token>"
    certificate_authority_data: "<base64 CA from kubeconfig>"   # recommended
```

| Key | Required | Description |
| --- | --- | --- |
| `token` | Yes | Bearer token of a ServiceAccount with rights to create VMs, DataVolumes and Secrets in the target namespace |
| `certificate_authority_data` | Recommended | `certificate-authority-data` from the cluster kubeconfig (base64) |
| `ssl_ca_cert` | Alternative to the above | Path to a PEM CA bundle |
| `private_key_path` | No | SSH private key used to access the systems as `cephuser`; `--ssh-private-key` overrides it |

The server URL, namespace, storage class and network come from
the namespace config, not from this file. Keys of `provider.ocpvirt` (for
example `server`, `namespace`, `storage_class`, `network`, `subnet`,
`root_disk_size`, `access_modes` or `datasources`) override the same keys of
the namespace config. The token and the CA are never logged or shown in error
messages.

## Namespace config

One YAML file per namespace in the
[provider configurations](../../conf/providers/README.md), named `<name>.yaml`.
Example: [`rdu3_ceph_jenkins`](../../conf/providers/ocpvirt/rdu3_ceph_jenkins.yaml).

| Key | Required | Description |
| --- | --- | --- |
| `server` | Yes | OpenShift API URL (`https://` only), e.g. `https://api.example:6443` |
| `namespace` | Yes | Tenant namespace for the VMs and DataVolumes |
| `storage_class` | Yes | StorageClass for the root and data DataVolumes |
| `network` | No | Multus network name, or `default` for pod networking (default) |
| `root_disk_size` | No | Root disk size (default `80Gi`) |
| `datasources` | Recommended | Map of the short image names of the VM configuration to full CDI DataSource URLs |
| `access_modes` | No | PVC access modes (default `ReadWriteOnce`) |
| `subnet` | No | Guest subnet hint, used when the guest subnet cannot be derived |

### Datasources map

A VM configuration can use short names; the namespace config expands them to
full URLs:

```yaml
# conf/os/ocpvirt/rhel-9-latest.yaml
image-name: datasource://rhel9

# conf/providers/ocpvirt/rdu3_ceph_jenkins.yaml
datasources:
  rhel9: datasource://openshift-virtualization-os-images/rhel9
  rhel10: datasource://openshift-virtualization-os-images/rhel10
```

When the nodes are created the URL becomes a CDI `sourceRef` on the root
DataVolume (a clone of the cluster `DataSource`):

```
OS conf:    datasource://rhel9
   | datasources map of the namespace config
full URL:   datasource://openshift-virtualization-os-images/rhel9
   | CDI sourceRef
DataVolume: sourceRef -> DataSource rhel9 in openshift-virtualization-os-images
```

## Importing images as DataSources

`cephforge provision datasource` (alias `ds`) imports a QCOW2 or ISO image from
an `https` URL and publishes it as a snapshot-backed CDI `DataSource` in the
namespace of the namespace config, ready to be used in the
[datasources map](#datasources-map). It works only with `--provider ocpvirt`
(the default).

```bash
uv run cephforge provision datasource \
    --source-url https://artifactory.example.invalid/repo/ceph-image-1.qcow2 \
    --name ceph-image-1 \
    -c ocpvirt_namespace=<name> \
    [-c storage_class=<storage-class>]
```

| Option | Description |
| --- | --- |
| `--source-url` | `https` URL of a `.qcow2` or `.iso` image (required) |
| `--name` | Name of the `DataSource` and its `VolumeSnapshot` (required, lowercase, at most 54 characters) |
| `-c ocpvirt_namespace=<name>` | Namespace config to use (required) |
| `-c storage_class=<name>` | Overrides `storage_class` of the namespace config |
| `--config` / `--credentials` | `provider.ocpvirt` credentials and the optional `artifactory` section, resolved like in [`provision up`](../provision/README.md#up) |

What the command does:

1. Computes the PVC size from the image (the virtual size in the qcow2
   header, the `Content-Length` of an ISO) plus the CDI overhead, rounded
   up to whole `Gi`.
2. For an Artifactory URL creates a temporary Secret with the header
   `Authorization: Bearer <artifactory.token>` (used as CDI
   `secretExtraHeaders`).
3. Creates a temporary `DataVolume` (`contentType: kubevirt`, for both
   QCOW2 and ISO) and waits until it is `Succeeded`.
4. Creates a `VolumeSnapshot` named `--name` and waits until it is ready.
5. Creates the `DataSource` named `--name` that references the snapshot.
6. Deletes the temporary `DataVolume`, PVC and Secret, also when a step fails.
   A snapshot without a `DataSource` is removed too.

The command fails when a `DataSource`, `VolumeSnapshot`, temporary
`DataVolume` or a PVC named `<name>-import` already exists; delete it first or
choose another name. The default `VolumeSnapshotClass` of the storage class is
used. While sizing the image, redirects are followed only over `https`, and the
token is dropped when a redirect changes the host or port.

The Artifactory token is read from the `artifactory` section of the same
configuration sources as the credentials (see the
[example file](cred-example.yaml)):

```yaml
artifactory:
  token: "<artifactory-token>"
```

An Artifactory URL (host containing `artifactory`) requires the token; without
it the command fails before any resource is created. The token is never logged
or shown in error messages.

## OS configuration (`conf/os/ocpvirt/*.yaml`)

Contains only:

- `image-name`: e.g. `datasource://rhel9` or `datasource://rhel10`.
- `setup`: the cloud-init user data (users, SSH keys, packages).

CPU, memory and the root disk size are **not** part of the OS configuration.
The sizing uses either `ocpvirt_profile` (instance type) or the explicit
`ocpvirt_cpu` + `ocpvirt_memory`; the root disk size comes from the namespace
config.

## Instance types (`ocpvirt_profile`)

By default the CPU and memory of a VM come from a cluster
**VirtualMachineClusterInstancetype**:

```bash
# default: o1.large (2 vCPU, 8Gi)
-c ocpvirt_profile=o1.xlarge   # override
```

List the available types on the cluster:

```bash
oc get virtualmachineclusterinstancetypes
```

**Recommended on RDU3 tenants:** `o1.*` / `u1.*` (general purpose, no dedicated
CPU). **`cx1.*`** profiles need `cpumanager=true` nodes and may fail to
schedule on some tenants.

## Custom CPU / memory (`ocpvirt_cpu` + `ocpvirt_memory`)

When no suitable instance type exists, pass explicit resources instead of a
profile. The VM is created with inline KubeVirt `domain.cpu` / `domain.memory`
and without `spec.instancetype`.

`domain.resources` requests and limits are set to the guest CPU + 1 and the
guest memory + 2Gi (KubeVirt overhead). Before any PVC or VM is created, the
bumped values are checked against the namespace LimitRange **max**; the run
fails early with a clear error when they do not fit.

```bash
# both required; mutually exclusive with ocpvirt_profile
-c ocpvirt_cpu=4 -c ocpvirt_memory=16Gi
# guest 4 / 16Gi; pod requests and limits 5 CPU / 18Gi
```

| Key | Alias | Description |
| --- | --- | --- |
| `ocpvirt_cpu` | `ocpvirt-cpu` | vCPU cores (positive integer) |
| `ocpvirt_memory` | `ocpvirt-memory` | Kubernetes quantity (`16Gi`) or integer GiB (`16` becomes `16Gi`) |
| `ocpvirt_secure_boot` | `ocpvirt-secure-boot` | EFI Secure Boot (`true`/`false`, default `true`) |

Rules:

- `ocpvirt_cpu` and `ocpvirt_memory` must be set together.
- Do **not** also set `ocpvirt_profile`.
- With only a profile (or neither), the default `o1.large` is used.
- Guest + bump must not exceed the LimitRange max (e.g. max CPU 20 means
  `ocpvirt_cpu` at most 19).
- Set `ocpvirt_secure_boot=false` for unsigned kernels; Secure Boot stays on by
  default.

### Pre-create ResourceQuota checks

Before any DataVolume or VirtualMachine is created, the namespace
`ResourceQuota` and the OpenShift `AppliedClusterResourceQuota`
(`status.total`) are checked, and the run fails early when the remaining
allowance is too low:

| Resource | What is charged | Quota keys |
| --- | --- | --- |
| PVC count | `(1 root + extra volumes) x nodes x 2` (CDI scratch headroom) | `persistentvolumeclaims` |
| Storage | `(2 x root_disk_size + 1 x blank disks) x nodes`; only the root disk gets the CDI 2x | `<storage_class>.storageclass.storage.k8s.io/requests.storage`, and the unscoped `requests.storage` when present |
| CPU / memory | One virt-launcher per node. Custom sizing: guest +1 CPU / +2Gi (same as `domain.resources`). Profile: the instance type guest only | `requests.cpu` / `limits.cpu`, `requests.memory` / `limits.memory` when present |

Absent keys are skipped and other hard entries (for example
`limits.ephemeral-storage: 0`) are ignored. One error lists every shortfall.
Quotas scoped only to `Terminating` pods are ignored, because the virt-launcher
pods are `NotTerminating`.

## Steps to generate the required configs

### 1. ServiceAccount token

Create or use a ServiceAccount in the config namespace with permissions to
manage VirtualMachines, DataVolumes, Secrets and PVCs in the **runtime**
namespace:

```bash
# Example: a long-lived token (adjust the ServiceAccount and namespace)
oc create token tenantaccess-cephci-executor -n ceph-jenkins--config --duration=8760h
```

Paste the token into the configuration under
`provider.ocpvirt.token`.

### 2. Cluster CA

From the kubeconfig used to reach the API:

```bash
kubectl config view --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}'
```

Set `certificate_authority_data` in the credentials file. Alternatively, save
the CA to a file and set `ssl_ca_cert`.

### 3. Namespace config

Get from the cluster or tenant admin:

- the API server URL (`oc whoami --show-server`)
- the runtime namespace (where the VMs run)
- the `storage_class` for the PVCs (e.g. `rh-restricted-nfs`)
- the Multus `network` name (e.g. `ceph-public`)

Create a namespace config named after your tenant (copy an existing RDU3
one and edit it).

### 4. Datasource URLs

Find the OS images in the virtualization namespace:

```bash
oc get datasource -n openshift-virtualization-os-images
```

Add them under `datasources` in the namespace config:

```yaml
datasources:
  rhel9: datasource://openshift-virtualization-os-images/rhel9
```

### 5. SSH access

- Create an SSH key pair, e.g.
  `ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_ceph -N ""`.
- Pass the private key with `--ssh-private-key`; the public key is authorized
  for `cephuser` and `root` through the cloud-init user data of the VM
  configuration. Alternatively set `private_key_path` in the credentials file
  (then the key must already be authorized by the VM configuration).

### 6. Verify the merged config (optional)

```bash
uv run python - <<'EOF'
from pathlib import Path
import yaml
from cephforge.providers.ocpvirt.config import OcpVirtConfig

cred = yaml.safe_load(Path("<your credentials file>").read_text())
cfg = OcpVirtConfig.from_sources(cred, "rdu3_ceph_jenkins")
print("server:", cfg.server)
print("namespace:", cfg.namespace)
print("datasources:", cfg.datasources)
EOF
```

## Custom config keys (`-c key=value`)

| Key | Default | Description |
| --- | --- | --- |
| `ocpvirt_namespace` | (required) | Name of a [namespace config](#namespace-config) |
| `ocpvirt_profile` | `o1.large` | VirtualMachineClusterInstancetype name (omit it when using custom CPU/memory) |
| `ocpvirt_cpu` | (none) | vCPU cores for the inline sizing; needs `ocpvirt_memory` |
| `ocpvirt_memory` | (none) | Memory quantity (e.g. `16Gi`); needs `ocpvirt_cpu` |
| `ocpvirt_secure_boot` | `true` | EFI Secure Boot |
| `pvc_batch_size` | `3` | Data DataVolumes created per batch |
| `vm_batch_size` | `1` | VirtualMachines created per batch |
| `storage_class` | (namespace config) | Storage class of [`provision datasource`](#importing-images-as-datasources) |
| `use_ipv6` | `false` | Record and connect to the IPv6 address of the nodes, see the [provision guide](../provision/README.md#up) |

## Example run

```bash
uv run cephforge provision up \
  --provider ocpvirt \
  --credentials /path/to/ocpvirt-cred.yaml \
  -c ocpvirt_namespace=rdu3_ceph_jenkins \
  -c ocpvirt_cpu=6 \
  -c ocpvirt_memory=24Gi \
  --env my-run \
  --os-conf conf/os/ocpvirt/rhel-9-latest.yaml \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf /path/to/cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_ceph \
  --log-dir /path/to/logs
```

The same options deploy Ceph in one run with
[`cephforge cluster deploy`](../cluster/README.md).

## Failed runs

The systems that were created are **not** deleted when a run fails or is
interrupted; the summary and the log file list them. Remove them from the
tenant namespace with `oc`, e.g. the VMs, the cloud-init Secrets and the
DataVolumes whose names start with the `--env` prefix.

## Existing namespace configs

| Namespace config | `-c ocpvirt_namespace=` |
| --- | --- |
| [RDU3 Ceph Jenkins](../../conf/providers/ocpvirt/rdu3_ceph_jenkins.yaml) | `rdu3_ceph_jenkins` |
| [RDU3 Ceph CI](../../conf/providers/ocpvirt/rdu3_ceph_ci.yaml) | `rdu3_ceph_ci` |
| [RDU3 Ceph Core](../../conf/providers/ocpvirt/rdu3_ceph_core.yaml) | `rdu3_ceph_core` |
| [RDU3 Ceph Perf](../../conf/providers/ocpvirt/rdu3_ceph_perf.yaml) | `rdu3_ceph_perf` |
| [RDU3 Ceph Sys Test](../../conf/providers/ocpvirt/rdu3_ceph_sys_test.yaml) | `rdu3_ceph_sys_test` |
| [RDU3 Ceph Teuthology](../../conf/providers/ocpvirt/rdu3_ceph_teuthology.yaml) | `rdu3_ceph_teuthology` |

## Related

- [Provision](../provision/README.md): the options shared by every provider.
- [Configuration](../configuration/README.md): the schema and how the
  files resolve.
- [Provider configurations](../../conf/providers/README.md): the namespace
  configs.
