# Configuration

Every `cephforge` tool reads one unified YAML schema: the provider
credentials, the subscription and mirror repositories, the registry logins
and the manifest repository. This page owns the schema and the rules that
resolve the file; the other guides list only the sections their own tool
reads.

The legacy `globals.<provider>-credentials`, `cdn_credentials` and
`repo.local` formats are not supported and are rejected.

## Where the configuration comes from

The base configuration file is the first of:

1. `--config <FILE>` (must exist)
2. the `CEPHFORGE_CONFIG` environment variable (must name an existing file)
3. `~/.cephforge.yaml`, if it exists

Without any of them the base configuration is empty. `--credentials <FILE>`
is optional; its sections are deep-merged over the base configuration and
win over it, key by key.

| Command | `--config` | `--credentials` |
| --- | --- | --- |
| `cephforge provision up` | Yes | Yes |
| `cephforge provision status` | Yes | Yes |
| `cephforge provision destroy` | Yes | Yes |
| `cephforge provision datasource` | Yes | Yes |
| `cephforge cluster deploy` | Yes | Yes |
| `cephforge manifest list` | Yes | No |

## Schema

Every section is optional; a tool fails only when a section it needs for
the run is missing.

```yaml
provider:
  ocpvirt: {token: "<token>"}            # see ../ocpvirt/cred-example.yaml
  ibmc: {api_key: "<api-key>"}           # see ../ibmc/cred-example.yaml
  onecloud: {api_key: "<api-token>"}     # see ../onecloud/cred-example.yaml
subscription-manager:
  cdn: {username: "<user>", password: "<password>"}
  stage: {username: "<user>", password: "<password>"}
repositories:
  local:
    rhel-9: ["<mirror-repo-url>"]
registries:
  "<registry-host>": {username: "<user>", password: "<password>"}
artifactory:
  token: "<artifactory-token>"
manifest:
  token_env: QE_CEPH_MANIFEST_TOKEN
```

| Section | Read by | Purpose |
| --- | --- | --- |
| `provider.<name>` | `provision up`, `status`, `destroy`, `datasource`, `cluster deploy` | Authentication and defaults of the provider of `--provider`. Required. See the [IBM Cloud VPC](../ibmc/README.md#credentials-provideribmc), [OCP Virtualization](../ocpvirt/README.md#credentials-providerocpvirt) and [OneCloud](../onecloud/README.md#credentials-provideronecloud) guides. |
| `subscription-manager.cdn`, `subscription-manager.stage` | `provision up`, `cluster deploy` | RHSM credentials for `--repo-mode cdn`, `stage` or `auto`. See [prerequisites](../provision/README.md#prerequisites). |
| `repositories.local.<os>` | `provision up`, `cluster deploy` | Local mirror `.repo` URLs per OS key, for `--repo-mode local` and the `auto` fallback. |
| `registries.<host>` | `cluster deploy` | `podman login` credentials, keyed by the registry host of the Ceph image. See [registry credentials](../cluster/README.md#registry-credentials). |
| `artifactory.token` | `provision datasource` | Bearer token for an Artifactory `--source-url`. See [importing images](../ocpvirt/README.md#importing-images-as-datasources). |
| `manifest` | `manifest list`, `cluster deploy` | Manifest repository, ref and token. See the [manifest guide](../manifest/README.md#configuration). |

Sections that a run does not need are ignored, so one file can hold all of
them.

## Example files

| File | Holds |
| --- | --- |
| [`ocpvirt/cred-example.yaml`](../ocpvirt/cred-example.yaml) | `provider.ocpvirt` and `artifactory` |
| [`ibmc/cred-example.yaml`](../ibmc/cred-example.yaml) | `provider.ibmc` |
| [`onecloud/cred-example.yaml`](../onecloud/cred-example.yaml) | `provider.onecloud` |
| [`manifest/config-example.yaml`](../manifest/config-example.yaml) | `manifest` |
| [`provision`](../provision/README.md#optional-prerequisite-credentials-example) | `subscription-manager` and `repositories` |

They hold placeholders only. Copy the ones you need into a single file,
fill in the secrets and keep your copy outside the repository.

## Rules

- A path given with `--config` or `CEPHFORGE_CONFIG` must exist; a missing
  `~/.cephforge.yaml` is not an error.
- The merge is a deep merge: `--credentials` can override one key of a
  section without repeating the rest of it.
- Keep files with secrets out of version control and set their mode to
  0600.
- Secrets are never printed, logged or included in error messages. An
  error names the missing or invalid key, never its value.

## Related

- [Provision](../provision/README.md): the commands that take these files.
- [Cluster](../cluster/README.md): the `registries` section and the build.
- [Manifest](../manifest/README.md): the `manifest` section.
