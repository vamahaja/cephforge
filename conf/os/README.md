# OS configurations

OS configurations describing the instances to create on a provider, passed to
`cephforge provision up` and `cephforge cluster deploy` with `--os-conf`.
They hold the real images, ids and settings of the test clouds:

```
uv run cephforge provision up --topology topologies/<component>/<file>.yaml \
  --provider <ibmc|ocpvirt|onecloud> \
  --os-conf conf/os/<provider>/<file>.yaml
```

`cephforge cluster deploy` takes the same option and additionally uses the
OS key (`id` and `version_id`) to select the build in the manifest.

## Layout

OS configurations are grouped in one directory per provider:

| Provider | Contents |
| --- | --- |
| [IBM Cloud VPC](ibmc/) | IBM Cloud VPC OS configurations. |
| [OCP Virtualization](ocpvirt/) | OCP Virtualization OS configurations. |
| [OneCloud](onecloud/) | OneCloud OS configurations. |

## Format

```yaml
version_id: "9.9"
id: rhel
repos:
  cdn:
    - rhel-9-for-x86_64-baseos-rpms
  local:
    - https://mirror.example.invalid/rhel-9/baseos.repo
instance:
  create:
    image-name: rhel-99-server-amd64-kvm
  setup: |
    #cloud-config
    users:
      - name: cephuser
```

| Key | Required | Description |
| --- | --- | --- |
| `id` | Yes | OS id as in `/etc/os-release`, for example `rhel`. |
| `version_id` | Yes | OS version, for example `9` or `9.9`. Must start with a numeric major version. |
| `repos` | No | Repository lists per mode: `cdn`, `stage` (subscription-manager repo ids) and `local` (`.repo` URLs). |
| `instance` | Yes | Mapping with the instance properties. |
| `instance.create` | Yes | Non-empty mapping of the properties sent to the provider. |
| `instance.setup` | No | String holding a YAML cloud-config mapping (the cloud-init user data). |

- `id` and `version_id` together form the OS key (`rhel` + `9.9` ->
  `rhel-9`) that selects the prerequisite steps, the local mirrors of
  `repositories.local.<os>` and the manifest record of
  `cephforge cluster deploy`. A file without them is rejected.
- `repos.cdn` and `repos.stage` are subscription-manager repository ids,
  `repos.local` is a list of `.repo` URLs. They can be overridden per run
  with `-c repos_cdn=<r1,r2>`, `-c repos_stage=<r1,r2>` and
  `-c repos_local=<u1,u2>`; see
  the [prerequisites](../../docs/provision/README.md#prerequisites).
- OneCloud ignores `instance.setup`, so its OS configurations have no
  `setup` section.
- `ibmc` and `ocpvirt`: `image-name` is a string, or a mapping from
  provider name to image that has an entry for the selected provider.
- `onecloud`: `image_id` and `imageID`, when present, are numeric ids.
- Each provider reads further keys from `instance.create`; the comments at the
  top of every file describe them, and the provider guides list them.
- Validation failures never include the OS configuration content in the
  message.

## Available OS configurations

| File | Provider | Image |
| --- | --- | --- |
| [`ibmc/rhel-9-latest.yaml`](ibmc/rhel-9-latest.yaml) | `ibmc` | Latest RHEL 9, VPC image `rhel-99-server-amd64-kvm` |
| [`ocpvirt/rhel-9-latest.yaml`](ocpvirt/rhel-9-latest.yaml) | `ocpvirt` | Latest RHEL 9, datasource `datasource://rhel9` |
| [`onecloud/rhel-9.8-server-x86_64-medium.yaml`](onecloud/rhel-9.8-server-x86_64-medium.yaml) | `onecloud` | RHEL 9.8, `image_id` 537, medium profile |
| [`ibmc/rhel-10-latest.yaml`](ibmc/rhel-10-latest.yaml) | `ibmc` | Latest RHEL 10, VPC image `rhel-103-server-amd64-kvm` |
| [`ocpvirt/rhel-10-latest.yaml`](ocpvirt/rhel-10-latest.yaml) | `ocpvirt` | Latest RHEL 10, datasource `datasource://rhel10` |
| [`onecloud/rhel-10.2-server-x86_64-medium.yaml`](onecloud/rhel-10.2-server-x86_64-medium.yaml) | `onecloud` | RHEL 10.2, `image_id` 536, medium profile |

## Adding an OS configuration

- Add the file to the directory of its provider, creating a new directory (and
  a row in the layout table) for a new provider.
- Name the file after the OS, without the cloud prefix, e.g.
  `ibmc/rhel-9.6.yaml`.
- Only RHEL 9 and RHEL 10 OS configurations are kept.
- Only public SSH keys belong in an OS configuration; never commit private
  keys, passwords or tokens.
- Add a row to the table above, and a case to
  `tests/unit/test_conf_examples.py`, which validates the OS configurations.
