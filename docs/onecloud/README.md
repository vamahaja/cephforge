# OneCloud (onecloud)

`cephforge provision up --provider onecloud` creates the systems of a
cluster topology as **OneCloud virtual machines**: all nodes are deployed
as one OneCloud cluster (`POST /clusters`), waits until every VM runs and
has an address and writes a cluster conf.

## Configuration overview

| Input | Purpose |
| --- | --- |
| `--topology` | Nodes, roles and data disks ([topologies](../../topologies/README.md)) |
| `--config` / `--credentials` | API token, endpoint, SSH keys and deployment defaults, in the `provider.onecloud` section ([example file](cred-example.yaml)) |
| `-c onecloud_*=<value>` | Optional per-run overrides of the deployment |
| `--os-conf` | Site, project, group, VLAN, image and resource profile ([OS configurations](../../conf/os/README.md)) |
| `--output-cluster-conf` | File to which the generated cluster-conf is written |

OneCloud ignores cloud-init user data, so the OS configurations have no `setup`
section and a node `cloud-data` is not used.

## Credentials (`provider.onecloud`)

The authentication is the `provider.onecloud` section of the configuration,
resolved as described in the
[configuration guide](../configuration/README.md). Copy the
[example file](cred-example.yaml), fill in the secrets and keep your copy
outside the repository.

```yaml
provider:
  onecloud:
    api_key: "<jwt-token>"
    base_url: "https://<portal>/api/v3"
    ssh_user: "onecloud-user"
    bootstrap_key_path: "~/.ssh/id_ecdsa_ciso"
    bootstrap_key_password: "<passphrase>"
    private_key_path: "~/.ssh/id_ed25519_onecloud"
    site: POK
```

| Key | Required | Description |
| --- | --- | --- |
| `api_key` | Yes | API token (JWT) of the OneCloud portal |
| `base_url` | Yes | API endpoint (`https://` only); the certificate is always verified |
| `username`, `password` | No | Portal user name and password |
| `ssh_user` | No | User of the cloud image (default `onecloud-user`) |
| `bootstrap_key_path` | No | Key of the first login (CISO certificate key) |
| `bootstrap_key_password` | No | Passphrase of the bootstrap key |
| `private_key_path` | No | Regular key used for the SSH connections after the bootstrap |
| `private_key_password` | No | Passphrase of `private_key_path` |
| `ca_cert_path` | No | CA bundle (PEM) when the API uses a private CA |
| `site` | No | Site code, e.g. `AUS`, `POK`, `RCH`, `TUC` (default `POK`) |
| `project_id`, `group_id` | No | Project and group of the deployment (group default `1`) |
| `default_vlan` | No | VLAN id; the API may replace it by one that exists at the site |
| `default_image_id` | No | Preferred image id |
| `default_resources` | No | Resource profile: `small`, `medium` or `large` (default `small`) |
| `default_arch` | No | Architecture (default `x86_64`) |

The token and the passphrases are never logged or shown in error messages.
Error messages name the missing key, never its value.

## OS configuration (`conf/os/onecloud/*.yaml`)

```yaml
version_id: 9.8
id: rhel
instance:
  create:
    image_id: 537
    projectID: 808
    site: TUC
    groupID: 1
    VLAN: 2231
    resources: medium
    arch: x86_64
    os: RHEL
```

| Key | Description |
| --- | --- |
| `image_id` (or `imageID`) | Preferred image; used when the site offers it, else the image of `version_id` (or the closest version) is picked |
| `projectID` (or `project_id`) | Project of the deployment; the first project of the site is used when it does not exist |
| `site`, `groupID`, `VLAN` | Site, group and VLAN of the deployment |
| `resources` | Resource profile of every VM |
| `arch` | Architecture; sent to the API only for `s390x` and `ppc64le` |
| `os` | Operating system filter of the image list (default `RedHat`) |

### Precedence

Each deployment value is taken from the first source that sets it:
`-c onecloud_*` > `provider.onecloud` > OS configuration > built-in default
(site `POK`, group `1`, resources `small`, arch `x86_64`). Project, VLAN and
image have no default: the API picks one when none is set. The ids in the
shipped OS configurations are placeholders; replace them with the ids of your
portal (`GET /vm/images`, `GET /projects`).

## Topology keys used by onecloud

| Key | Description |
| --- | --- |
| `node<N>.no-of-volumes` and `disk-size` | Extra data disks (0-32) and their size in GB; `disk-size` is required with volumes. Nodes with the role `win-iscsi-clients` get none |
| `node<N>.id` | Node id reported in the summary |

The VM name is `ci-<env>-<run id>-node<N>`; OneCloud limits it to 25
characters of letters, digits and `-`. The run id is dropped, then the `--env`
name, when the name would be longer.

## Custom config keys

| Key | Description |
| --- | --- |
| `onecloud_site` | Site code |
| `onecloud_project_id` | Project id |
| `onecloud_group_id` | Group id |
| `onecloud_vlan` | VLAN id |
| `onecloud_image_id` | Preferred image id |
| `onecloud_resources` | Resource profile |

## What a run does

1. Validates the credentials, the OS configuration and the topology. No API
   request is made and nothing is created on failure.
2. Resolves the VLAN, the image and the project of the site.
3. Deploys all VMs as one cluster. When the image is refused for the site,
   another image is tried (at most five). The cluster request is never repeated
   otherwise.
4. Waits up to 30 minutes until every VM is `on` and has an address.
5. Checks that the extra disks of every VM match the topology and compares
   the number of VMs with the cluster layout.
6. Connects to the nodes (see [SSH access](#ssh-access)), reads the data disks
   of the nodes that expect volumes and writes the cluster conf to
   `--output-cluster-conf`.

## SSH access

The images have one user (`ssh_user`), used for both the regular and the root
connection. After the VMs are created the tool waits 75 seconds, then connects
to every node with `private_key_path` (or `--ssh-private-key`). OneCloud
ignores cloud-init, so that key must already be authorized on the image.

With a `bootstrap_key_path` (a CISO certificate key that only OpenSSH
understands) the tool first logs in once with the system `ssh` client and
authorizes the public key of the regular key (`<private key>.pub`) for
`cephuser` and `root`. Afterwards the nodes are reached as `cephuser` and
`root` with the regular key. The passphrase of the bootstrap key is handed to
`ssh` through the environment of the child process; it is never written to
disk, put on a command line or logged. The system `ssh` client is required
for this.

## Example run

```bash
uv run cephforge provision up \
  --provider onecloud \
  --credentials /path/to/onecloud-cred.yaml \
  -c onecloud_site=POK \
  --env my-run \
  --os-conf conf/os/onecloud/<file>.yaml \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf /path/to/cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_onecloud \
  --log-dir /path/to/logs
```

The 6 node + 2 client topology is the
[OneCloud 6-node topology](../../topologies/onecloud/6node-2client-cluster.yaml).

`--image <image id>` (a positive number) overrides the image of the OS
configuration.

## Failed runs

The VMs that were created are **not** deleted when a run fails or is
interrupted. Remove them with `cephforge provision destroy` (below) or in the
OneCloud portal (the VM names start with `ci-`).

## Destroying a cluster

```
uv run cephforge provision destroy \
    --topology <topology.yaml> \
    --provider onecloud \
    --env <name> \
    --credentials <credentials.yaml> \
    [--dry-run]
```

The tool lists the OneCloud clusters named `<cluster>-<env>-<run id>` (the
cluster `name` of the topology, the `--env` value and the run id of the
`provision up` run) and no others. For each of them it deletes the VMs, waits
up to 15 minutes until they are gone, then deletes the cluster. A cluster that
the API does not allow to delete is left in place. `--dry-run` only lists the
VMs that would be deleted. The credentials file is the one of `provision up`;
no OS configuration is needed.

## Related

- [Provision](../provision/README.md): the options shared by every provider.
- [Configuration](../configuration/README.md): the schema and how the
  files resolve.
- [OS configurations](../../conf/os/README.md): where the OneCloud
  deployment values live.
