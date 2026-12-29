# Manifest

`cephforge manifest list` reads the build details from the
[qe-ceph-manifest](https://github.com/ibmstorage/qe-ceph-manifest) repository:
the Ceph version, the RPM repositories and the container images of each build.
It only reads; nothing is created or changed.

## Usage

```
uv run cephforge manifest list --flavor <community|redhat|ibm> \
    [--release <name>] [--build <name>] [--os <name>] [--datacenter <name>] \
    [--output <json|yaml>] [--summary] [--config <file>] [--log-level <level>]
```

| Option | Manifest key | Description |
| --- | --- | --- |
| `--flavor` | Directory | `community` (`ceph/`), `redhat` (`redhat/`) or `ibm` (`ibm/`). Required. |
| `--release` | File name without `.yaml` | For example `squid`, `8.1`, `9.0`. Default: all known releases of the flavor. |
| `--build` | Top-level key | For example `nightly`, `stable`, `rc`, `respin`, `released`, `z3`. `latest` is an alias of `nightly` and `sanity` of `stable`. Default: all. |
| `--os` | Key under `repositories.<datacenter>` and `repo_ids` | OS and major version, for example `rhel-9` or `centos-9`. Keeps the builds that have it and reduces the repositories and repo ids to it. Default: all. It is not `provision up --os-conf`, which is a file. |
| `--datacenter` | Key under `repositories` | For example `default` or `eu-de`. Keeps the builds with a repository there and reduces `repositories` to it. Default: all. |
| `--output` | | `json` (default) or `yaml`. |
| `--summary` | | Only `flavor`, `release`, `build`, `ceph_version` and `os`. Without it every record also has `repositories`, `images` and, when present, `repo_ids`. |
| `--config` | | Configuration file, see [Configuration](#configuration). |
| `--log-level` | | `debug`, `info`, `warning` (default) or `error`. Logs go to stderr. |

`--release` is the manifest file name. The manifest key `version` (the Ceph
NVR, for example `19.2.3-414`) is shown as `ceph_version`.

### Examples

List all the community builds (one `nightly` record per release, summary only):

```
uv run cephforge manifest list --flavor community --summary
```

List the squid builds:

```
uv run cephforge manifest list --flavor community --release squid
```

List the latest squid build:

```
uv run cephforge manifest list --flavor community --release squid --build latest
```

```json
[
  {
    "flavor": "community",
    "release": "squid",
    "build": "nightly",
    "ceph_version": "19.2.3-414.g5df0dd50",
    "os": ["centos-9"],
    "repositories": {
      "default": {
        "centos-9": "https://3.chacra.ceph.com/repos/ceph/squid/<sha>/centos/9/flavors/default/repo"
      }
    },
    "images": {
      "ceph-base": "quay.ceph.io/ceph-ci/ceph:<sha>",
      "nvmeof": "quay.io/ceph/nvmeof:1.1.0",
      "nvmeof-cli": "quay.io/ceph/nvmeof-cli:1.1.0"
    }
  }
]
```

Other combinations:

```
# IBM 9.0 builds that support RHEL 10, summary only
uv run cephforge manifest list --flavor ibm --release 9.0 --os rhel-10 --summary

# The Red Hat 8.1 GA repository for RHEL 9 in the eu-de datacenter, as YAML
uv run cephforge manifest list --flavor redhat --release 8.1 --build released \
    --os rhel-9 --datacenter eu-de --output yaml
```

Notes:

- The output is a list on stdout. When nothing matches it is `[]` and a note
  is printed on stderr. An unknown `--os`, `--datacenter` or `--build` value
  matches nothing; it is not an error.
- Without `--release` the tool reads each release of the flavor (one request
  each) and skips the ones that have no file.
- Records are ordered by release (numbers first, then names) and by build:
  `nightly`, `stable`, `rc`, `respin`, `released`, `hotfix`, `z<N>` (newest
  first), then any other section name.

| Exit code | Meaning |
| --- | --- |
| 0 | Success, also when nothing matches. |
| 1 | A manifest file could not be downloaded (network, TLS or HTTP error) or is not a valid manifest. |
| 2 | Usage or validation error, including an invalid `--config` file or a `token_env` variable that is not set. |

## Configuration

By default the tool reads the public repository over HTTPS without
authentication. To use another manifest repository, a branch or tag, or a
private repository, pass a YAML file with `--config`, resolved as described
in the [configuration guide](../configuration/README.md); without any file
the defaults below apply. Only the `manifest` section is read, so the file
can be the same unified file that holds the `provider.<name>` sections. See
the [example configuration file](config-example.yaml).

| Key | Default | Description |
| --- | --- | --- |
| `manifest.url` | `https://raw.githubusercontent.com/ibmstorage/qe-ceph-manifest` | Base URL of the raw files. Must be `https`, without user, password, query or fragment. |
| `manifest.ref` | `main` | Branch or tag. The file URL is `<url>/<ref>/<directory>/<release>.yaml`. |
| `manifest.token_env` | none | Name of the environment variable that holds the access token, sent as `Authorization: Bearer <token>`. Without it and without `manifest.token` the access is anonymous. |
| `manifest.token` | none | The access token itself; takes precedence over `token_env`. Prefer `token_env` and keep a file with a token at mode 0600. |
| `manifest.releases.<flavor>` | built-in list | Releases read when `--release` is not given. |

The built-in releases are `main`, `squid`, `tentacle`, `umbrella` for
`community` and `5.3`, `6.1`, `7.0`, `7.1`, `8.0`, `8.1`, `9.0`, `9.1`, `9.2`,
`10.0` for `redhat` and `ibm`. The manifest repository cannot be listed over a
raw URL, so a release that is not in the list (a new one) needs `--release` or
`manifest.releases`.

Security:

- Prefer `manifest.token_env`, so the token is read from the environment and
  not stored in a file. The token is not shown in messages, logs or errors.
- TLS certificates are always verified; `http://` URLs are rejected.
- Downloads use timeouts (10 seconds to connect, 30 seconds to read).

```
export QE_CEPH_MANIFEST_TOKEN=<token>
uv run cephforge manifest list --config ./manifest.yaml --flavor ibm --release 9.2
```

## Manifest format

The repository holds one YAML file per release:

| Path | Flavor | Files |
| --- | --- | --- |
| `ceph/<release>.yaml` | `community` | `main`, `squid`, `tentacle`, `umbrella` |
| `redhat/<release>.yaml` | `redhat` | `5.3` to `10.0` |
| `ibm/<release>.yaml` | `ibm` | `5.3` to `10.0` |

The content of a file is a mapping of build sections. The schema is documented
in the repository README; this is what the files contain:

```yaml
<build>:                      # a build section, see below
  version: <ceph-nvr>         # Ceph NVR based on ceph-common
  repositories:
    default:                  # datacenter
      <os>: <repository url>  # for example rhel-9: https://...
    eu-de:
      <os>: <repository url>
  images:
    ceph-base: <image>        # the Ceph container image
    <name>: <image>           # other images, for example grafana_image
  repo_ids:                   # optional
    <os>: <repository id>
```

### Build sections (first level)

| Key | Content |
| --- | --- |
| `nightly` | The last nightly or CI build. The alias `latest` maps to it. |
| `stable` | A nightly build that passed the sanity suite. The alias `sanity` maps to it. |
| `rc` | The release candidate build. |
| `respin` | A respin of the latest release. |
| `released` | The latest generally available build. |
| `z<N>` | The generally available `N`-th z-stream build, for example `z3`. |

Some files have other sections, for example `hotfix`, `rocky10`, `ubi9` or
`z3_belgacom_hotfix`. The tool lists every section of a file. Community files
mostly have only `nightly`. A file has one section per key, not a history of
builds.

### Keys of a section (second level)

| Key | Type | Description |
| --- | --- | --- |
| `version` | string | Ceph NVR, for example `19.2.1-448`. Shown as `ceph_version`. |
| `repositories` | map | `{datacenter: {os: repository url}}`. |
| `images` | map | `{name: container image}`. `ceph-base` is the Ceph image; others are for example `grafana_image`, `haproxy_image`, `nvmeof`. |
| `repo_ids` | map | `{os: repository id}`. Only some `redhat` sections have it (`released`, `respin`, `zN`). |

Values found in the manifest at the time of writing:

- Datacenters: `default` and `eu-de`. The manifest README schema also lists
  `tucson`, but no file uses it.
- OS: `rhel-8`, `rhel-9`, `rhel-10`, `centos-9` and `rocky-10`. A section only
  has the OS values it supports, so one release can differ per build.
- Repository URLs are `.repo` files or `baseurl` directories, from public
  mirrors, the build systems or the lab mirror (`eu-de`).
- Image registries follow the build stage: community builds use `quay.ceph.io`
  and `quay.io`; nightly, stable, rc and respin builds use staging registries;
  `released` and `zN` builds use the production registries.

### How a build is resolved

The tool downloads `<flavor directory>/<release>.yaml` and reads the section of
`--build`; the repository is `repositories[datacenter][os]` and, for `redhat`,
the repo id is `repo_ids[os]`. The `--release` value is the file name as
is, for example `squid`.

## Reference

- [qe-ceph-manifest](https://github.com/ibmstorage/qe-ceph-manifest): the
  manifest repository and its schema.

## Related

- [Configuration](../configuration/README.md): the `manifest` section and
  how the file resolves.
- [Cluster](../cluster/README.md): the command that resolves a build from
  the manifest.
