<!--
Template: a provider. Copy to docs/<provider>/README.md.

<provider>  the value of --provider, e.g. ocpvirt
<Provider>  the product name, e.g. OCP Virtualization (KubeVirt)

Keep the sections below in this order. Delete a section that does not
apply; do not rename one. Delete every comment like this one.
Read templates/docs/README.md before you start.
-->

# <Provider> (<provider>)

<!-- One paragraph: what `provision up --provider <provider>` creates,
on what, and what it writes. Name the API or product, not the internals. -->

`cephforge provision up --provider <provider>` creates the systems of a
cluster topology as **<resource type>**, <what else it registers or
waits for> and writes a cluster conf.

## Inputs

| Input | Purpose |
| --- | --- |
| `--topology` | Nodes, roles and data disks ([topologies](../../topologies/README.md)) |
| `--config` / `--credentials` | <What of the auth lives here>, in the `provider.<provider>` section ([example file](cred-example.yaml)) |
| `-c <provider>_<selector>=<name>` | <The provider configuration file, or "Optional per-run overrides"> ([provider configurations](../../conf/providers/README.md)) |
| `--os-conf` | <What this provider reads from it> ([OS configurations](../../conf/os/README.md)) |
| `--output-cluster-conf` | File to which the generated cluster conf is written |

<!-- Add one sentence for anything a reader would get wrong, e.g.
"OneCloud ignores cloud-init user data, so the OS configurations have no
`setup` section." -->

## Credentials (`provider.<provider>`)

The authentication is the `provider.<provider>` section of the
configuration, resolved as described in the
[provision guide](../provision/README.md#up). Copy the
[example file](cred-example.yaml), fill in the secrets and keep your copy
outside the repository.

```yaml
provider:
  <provider>:
    <key>: "<placeholder>"
```

| Key | Required | Description |
| --- | --- | --- |
| `<key>` | Yes | <...> |
| `<key>` | Yes, unless <the provider file sets `<other>`> | <...> |
| `<key>` | No | <...> |

<!-- State explicitly which secrets never reach the log or an error
message. Keep this honest: only claim what the code masks. -->

The <token / API key> and the passphrases are never logged or shown in
error messages.

## Provider configuration file

<!-- Delete this section when the provider has no file under
conf/providers/ (say so instead, and name where the values come from). -->

One YAML file per <namespace / VPC / site> in the
[provider configurations](../../conf/providers/README.md), selected with
`-c <provider>_<selector>=<name>`, where `<name>` is the file name
without `.yaml`.

| Key | Required | Description |
| --- | --- | --- |
| `<key>` | Yes | <...> |

## OS configuration keys

<!-- Only the keys THIS provider reads from --os-conf. The shared format
is documented in conf/os/README.md; link, do not restate. -->

```yaml
instance:
  create:
    <key>: <value>
```

| Key | Required | Description |
| --- | --- | --- |
| `<key>` | Yes, here or in <the provider file> | <...> |

## Precedence

<!-- One row per value that more than one source can set. Always phrase
the order as "first one set wins". -->

| Value | Order (first one set wins) |
| --- | --- |
| <Image> | `-c <key>` > node `<key>` > <provider file> > OS conf `<key>` |

## Topology keys used by `<provider>`

| Key | Description |
| --- | --- |
| `node<N>.<key>` | <...> |

<!-- Name every limit the provider imposes on a topology, e.g. volume
counts, name lengths and how a too-long name is shortened. -->

## Custom config keys (`-c key=value`)

| Key | Default | Description |
| --- | --- | --- |
| `<provider>_<selector>` | (required) | Name of a [provider configuration file](#provider-configuration-file) |
| `<provider>_<key>` | `<value>` | <...> |

## What a run does

1. Validates <what>. No API request is made and nothing is created on
   failure.
2. <Resolves the ids and names that the API needs, so that configuration
   errors surface before anything is created.>
3. <Creates the resources: concurrency, batching, retries.>
4. <Waits: for what, how long, and what happens on timeout.>
5. <Checks the result against the topology.>
6. Connects to the nodes, reads the data disks and writes the cluster
   conf to `--output-cluster-conf`.

## Setup

<!-- How a new user obtains every required value, as commands they can
run. One numbered sub-section per credential or configuration file. -->

### 1. <Credential>

```bash
<cli command that prints the value>
```

### 2. SSH access

- Create an SSH key pair, e.g.
  `ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519_ceph -N ""`.
- <How the public key reaches the systems on this provider.>
- Pass the private key with `--ssh-private-key`, or set
  `private_key_path` in the configuration.

## <Provider-specific topics>

<!-- Everything that exists only on this provider: quota or limit
checks, instance types, image import, a bootstrap login. Use one H2 per
topic, placed here, so the shared sections stay comparable across the
providers. Delete when there is nothing. -->

## Example run

```bash
uv run cephforge provision up \
  --provider <provider> \
  --credentials /path/to/<provider>-cred.yaml \
  -c <provider>_<selector>=<name> \
  --env my-run \
  --os-conf conf/os/<provider>/<file>.yaml \
  --topology topologies/minimal/4node-3mon-2osd-1client.yaml \
  --output-cluster-conf /path/to/cluster-conf.yaml \
  --ssh-private-key ~/.ssh/id_ed25519_ceph \
  --log-dir /path/to/logs
```

The same options deploy Ceph in one run with
[`cephforge cluster deploy`](../cluster/README.md).

## Failed runs

The systems that were created are **not** deleted when a run fails or is
interrupted; the summary and the log file list them. Remove them with
`cephforge provision destroy` or <the provider's own tool>.

## Available <provider configurations>

<!-- Inventory table. A test enforces that it matches the files on
disk, so add a row in the same change that adds a file. -->

| File | `-c <provider>_<selector>=` | Notes |
| --- | --- | --- |
| [`<name>.yaml`](../../conf/providers/<provider>/<name>.yaml) | `<name>` | <...> |

## Related

- [Provision](../provision/README.md): the options shared by every provider.
- [Cluster conf](../cluster-conf/README.md): the file a run writes.
