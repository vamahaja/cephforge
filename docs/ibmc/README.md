# IBM Cloud VPC (ibmc)

`cephforge provision up --provider ibmc` creates the systems of a cluster
topology as **IBM Cloud VPC virtual server instances**, registers their DNS
A and PTR records in IBM Cloud DNS Services and writes a cluster conf.

## Configuration overview

Four inputs are used: the cluster topology, the authentication, the VPC
platform and the guest image with its cloud-init:

| Input | Purpose |
| --- | --- |
| `--topology` | Nodes, roles, data disks, optional placement ([topologies](../../topologies/README.md)) |
| `--config` / `--credentials` | API key, resource group, DNS service and VPC defaults, in the `provider.ibmc` section ([example file](cred-example.yaml)) |
| `-c ibmc_vpc=<name>` | Optional VPC platform file ([provider configurations](../../conf/providers/README.md)) |
| `--os-conf` | Image, profile, key, security group and cloud-init ([OS configurations](../../conf/os/README.md)) |
| `--output-cluster-conf` | File to which the generated cluster-conf is written |

The platform file is optional. Without it, every VPC value comes from the
`provider.ibmc` section and the OS configuration. A platform value wins over
the same value of the `provider.ibmc` section.

## Credentials (`provider.ibmc`)

The authentication is the `provider.ibmc` section of the configuration,
resolved as described in the
[configuration guide](../configuration/README.md). Copy the
[example file](cred-example.yaml), fill in the secrets and keep your copy
outside the repository.

```yaml
provider:
  ibmc:
    api_key: "<ibm-cloud-api-key>"
    service_url: "https://<region>.iaas.cloud.ibm.com/v1"
    resource_group_id: "<resource-group-id>"
    dns_svc_id: "<dns-services-guid>"
    zone_name: "<dns-zone>"
    vpc_name: "<vpc>"
    zone_id_model_name: "<region>-1"
    private_key_path: "~/.ssh/id_ed25519"
```

| Key | Required | Description |
| --- | --- | --- |
| `api_key` | Yes | IBM Cloud API key |
| `resource_group_id` | Yes | Id of the resource group of the instances |
| `dns_svc_id` | Yes | GUID of the DNS Services instance that holds the zone |
| `service_url` | Yes, unless the platform file has `service_url` | Regional VPC API endpoint (`https://` only) |
| `zone_name` | Yes, unless the platform file has `dns_zone_name` | DNS zone of the node records |
| `vpc_name` | Yes, unless the platform file has `vpc_name` | Name of the VPC |
| `zone_id_model_name` | Yes, unless the platform file has `datacenters` | Zone (datacenter) of the instances, e.g. `us-south-1` |
| `private_key_path` | No | SSH private key used to access the systems as `cephuser`; `--ssh-private-key` overrides it |
| `ssh_key_fingerprints` | No | `SHA256:` fingerprints of extra SSH keys injected in the instances |
| `volume_profile` | No | Profile of the boot and data volumes (default `sdp`) |

The API key is never logged or shown in error messages. Error messages name the
missing key, never its value.

## Platform file

One YAML file per VPC, named `<name>.yaml`, that describes the VPC; select
it with `-c ibmc_vpc=<name>`; the name may contain letters, digits, `_` and
`-`. The files of the test VPCs are in
[provider configurations](../../conf/providers/README.md).

| Key | Required | Description |
| --- | --- | --- |
| `vpc_name` | No | Name of the VPC |
| `service_url` | No | Regional VPC API URL (`https://` only) |
| `dns_zone_name` | No | DNS zone of the node records |
| `datacenters` | No | Zones of the VPC; one is picked at random per run |
| `networks` | No | Default subnet name per datacenter |
| `subnet_catalog` | No | `{datacenter: {ceph: [subnets]}}` for nodes with a `location` |
| `zone_aliases` | No | Zone labels (`zone-1`) mapped to datacenters |
| `private_key` | No | Name of the SSH key registered in IBM Cloud |
| `security_group` | No | Security group of the primary interface |
| `profile` | No | Default instance profile |
| `volume_profile` | No | Profile of the boot and data volumes |
| `ssh_key_fingerprints` | No | Extra SSH key fingerprints |

`volume_profile` defaults to `sdp`, and to `general-purpose` on the VPC
`ci-vpc-01`, which has no SDP.

## OS configuration (`conf/os/ibmc/*.yaml`)

```yaml
instance:
  create:
    image-name: rhel-99-server-amd64-kvm
    private_key: <ssh-key-name>
    # optional: network_name, group_access, profile
  setup: |
    #cloud-config
    ...
```

- `image-name` is required, here or in the cluster topology. It is the name
  of a VPC image.
- `private_key`, `group_access` (security group) and `profile` are required,
  here or in the platform file (`private_key`, `security_group`, `profile`).
- `network_name` (subnet) is required when the platform file has no subnet for
  the datacenter.
- `setup` is the cloud-init user data. A node `cloud-data` overrides it.

The OS configuration values are fallbacks: the platform file wins.

### Precedence

| Value | Order (first one set wins) |
| --- | --- |
| Image | node `image-name` > cluster `image-name` > OS conf `image-name` |
| Profile | `-c ibmc_profile` > node `flavor` > platform `profile` > OS conf `profile` |
| Subnet, SSH key name, security group | platform file > OS conf (`network_name`, `private_key`, `group_access`) |
| User data | node `cloud-data` > OS conf `setup` |

## Cluster topology keys used by ibmc

| Key | Description |
| --- | --- |
| `node<N>.no-of-volumes` and `disk-size` | Extra data volumes (0-32) and their size in GB; `disk-size` is required with volumes |
| `node<N>.location` | Datacenter or `zone-N` alias; the node gets a subnet of that datacenter, spread round-robin over `subnet_catalog` |
| `node<N>.flavor` | Instance profile of the node (ignored when `ibmc_profile` is set) |
| `node<N>.image-name` | Image of the node |
| `node<N>.cloud-data` | Cloud-init user data of the node |

## Custom config keys

| Key | Default | Description |
| --- | --- | --- |
| `ibmc_vpc` | (none) | Name of a [platform file](#platform-file) |
| `ibmc_profile` | (none) | Instance profile of every node; wins over node `flavor` |
| `ibmc_spawn_interval` | `1` | Seconds between the starts of two instance creations (0-3600) |
| `ibmc_max_workers` | `50` | Instances created concurrently (1-256) |

## What a run does

1. Validates the credentials, the platform file, the OS configuration and the
   cluster topology. No API request is made and nothing is created on failure.
2. Resolves the VPC, subnets, security group, images, SSH key and the DNS zone
   once, so configuration errors show up before anything is created.
3. Creates the instances concurrently, each with its boot and data volumes, and
   waits for them to run. Each node is wrapped in a retry; a failed attempt
   removes the instance, volumes and DNS records it created before it is
   retried.
4. Creates the DNS A and PTR records of every node.
5. Compares the number of created nodes with the cluster layout.
6. Connects to the nodes, reads the data disks of the nodes that expect volumes
   and writes the cluster conf to `--output-cluster-conf`.

A name that already exists is an error; pre-existing resources are never
deleted. Instances that were created successfully are never deleted either.

## Steps to generate the required configs

### 1. API key and resource group

```bash
ibmcloud iam api-key-create cephforge        # api_key
ibmcloud resource groups                       # resource_group_id
```

### 2. DNS Services and zone

```bash
ibmcloud resource service-instances --service-name dns-svcs   # dns_svc_id (GUID)
ibmcloud dns zones -i <dns-instance>                          # zone_name
```

### 3. VPC, subnets, security group and image

```bash
ibmcloud is vpcs
ibmcloud is subnets
ibmcloud is security-groups
ibmcloud is images
ibmcloud is keys
```

Put the values in the platform file (`vpc_name`, `datacenters`, `networks`,
`security_group`, `private_key`) and use an image name for `image-name` in the
VM configuration.

### 4. SSH access

- Create an SSH key pair, e.g.
  `ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_ceph -N ""`.
- Register the public key in IBM Cloud; its name is the `private_key` of the
  platform file or the VM configuration.
- Pass the private key with `--ssh-private-key`, or set `private_key_path` in
  the credentials file.

## Example run

```bash
uv run cephforge provision up \
  --provider ibmc \
  --credentials /path/to/ibmc-cred.yaml \
  -c ibmc_vpc=<name> \
  --env my-run \
  --os-conf conf/os/ibmc/rhel-9-latest.yaml \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf /path/to/cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_ceph \
  --log-dir /path/to/logs
```

## Failed runs

The systems that were created are **not** deleted when a run fails or is
interrupted. Their id, hostname and IP are printed on stderr; remove them
in the IBM Cloud console or with `ibmcloud is instance-delete`, and delete
their DNS records.

## Related

- [Provision](../provision/README.md): the options shared by every provider.
- [Configuration](../configuration/README.md): the schema and how the
  files resolve.
- [Provider configurations](../../conf/providers/README.md): the VPC
  platform files.
