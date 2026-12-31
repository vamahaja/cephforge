# Container image

The [`Containerfile`](../../deploy/Containerfile) in `deploy/` builds an
image whose entrypoint is `cephforge`, so
`podman run <image> cluster deploy ...` runs the same command as
`uv run cephforge cluster deploy ...`. The image holds the code, the
[OS configurations](../../conf/os/README.md), the
[provider configurations](../../conf/providers/README.md) and the
[topologies](../../topologies/README.md); the configuration file and the SSH
key are never part of it and are mounted at run time.

## Format

| Item | Value |
| --- | --- |
| Base image | `python:3.12-slim` |
| Packages | `ca-certificates`, `curl`, `git`, `openssh-client` (the system `ssh` is used for the first login of OneCloud systems) |
| `uv` | Pinned to an exact release in the `COPY --from` line of the `Containerfile`; copied to `/bin/uv` and kept in the image |
| Working directory | `/workspace`, holding `conf/`, `topologies/` and the virtual environment `/workspace/.venv` |
| Not in the image | `tests/`, `docs/`, `templates/`, `.git` and credential file patterns (see [`Containerfile.containerignore`](../../deploy/Containerfile.containerignore)) |
| `PATH` | Starts with `/workspace/.venv/bin` |
| User | `1001` in group `0` (root); group permissions on `/workspace` and `HOME` equal the owner permissions, so any UID in group `0` can use the image |
| `HOME` | `/home/cephforge` |
| Entrypoint | `["cephforge"]` |
| Default command | `["--help"]` |

## Rules

- The image never runs `uv`: the entrypoint is `cephforge` from the virtual
  environment, so nothing is installed or written at start-up and the root
  filesystem can be read-only.
- Run it with a writable `/tmp` (a `tmpfs` or an `emptyDir`): the first
  login of OneCloud systems creates a temporary helper file there.
- `--log-dir` and `--output-cluster-conf` must name a writable directory
  outside the image. `--log-dir` is created with mode 0700 and the log file
  with mode 0600; the cluster conf is written with mode 0600.
- Mount the configuration file and the SSH key read-only and point
  `CEPHFORGE_CONFIG` at the file. Pass `--ssh-private-key` explicitly; the
  public key `<private key>.pub` next to it is used by default. How the
  configuration file resolves is described in the
  [Configuration guide](../configuration/README.md).
- The container must be able to reach the provider API and, for the later
  steps of `cluster deploy`, the created systems over SSH.
- The files you mount must be readable by UID `1001` or by the user you run
  as; see the options in [Commands](#commands).

## Commands

Build the image from the repository root:

```bash
podman build -f deploy/Containerfile -t cephforge:<tag> .
```

Print the help of the image (the default command):

```bash
podman run --rm cephforge:<tag>
podman run --rm cephforge:<tag> cluster deploy --help
```

Deploy a cluster with the configuration and the key mounted read-only and a
writable directory `<run-dir>` for the log and the cluster conf:

```bash
podman run --rm \
    --userns=keep-id:uid=1001,gid=0 \
    --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges \
    -e CEPHFORGE_CONFIG=/etc/cephforge/config/cephforge.yaml \
    -v <config-dir>/cephforge.yaml:/etc/cephforge/config/cephforge.yaml:ro,z \
    -v <ssh-dir>/id_ed25519:/etc/cephforge/ssh/id_ed25519:ro,z \
    -v <ssh-dir>/id_ed25519.pub:/etc/cephforge/ssh/id_ed25519.pub:ro,z \
    -v <run-dir>:/var/cephforge/run:z \
    cephforge:<tag> \
    cluster deploy \
    --topology /workspace/topologies/minimal/4node-3mon-2osd-1client.yaml \
    --provider ocpvirt \
    --os-conf /workspace/conf/os/ocpvirt/rhel-9-latest.yaml \
    --env <name> \
    --ssh-private-key /etc/cephforge/ssh/id_ed25519 \
    --output-cluster-conf /var/cephforge/run/cluster-conf.yaml \
    --log-dir /var/cephforge/run/logs \
    --flavor redhat --release 9.1 --build latest \
    -c ocpvirt_namespace=<namespace>
```

- `--userns=keep-id:uid=1001,gid=0` (rootless Podman) maps your user to UID
  `1001` and group `0` inside the container, so your 0600 files are readable
  and `<run-dir>` is writable. With Docker use `--user "$(id -u):0"`
  instead.
- The `z` mount option relabels the mounted files for SELinux; omit it where
  SELinux is not enforcing.
- The other options of the command are those of
  [`cluster deploy`](../cluster/README.md); `--topology` and `--os-conf`
  name files of the image under `/workspace`.

### Keep the container running

To work in one container instead of starting a new one for each command, as
the [OpenShift pod](../../deploy/openshift/README.md) does, start it detached
with `sleep infinity` in place of the entrypoint and run the commands in it
with `podman exec`. The mounts and the security options are those of the
command above:

```bash
podman run -d --name cephforge \
    --userns=keep-id:uid=1001,gid=0 \
    --read-only --tmpfs /tmp \
    --cap-drop ALL --security-opt no-new-privileges \
    -e CEPHFORGE_CONFIG=/etc/cephforge/config/cephforge.yaml \
    -v <config-dir>/cephforge.yaml:/etc/cephforge/config/cephforge.yaml:ro,z \
    -v <ssh-dir>/id_ed25519:/etc/cephforge/ssh/id_ed25519:ro,z \
    -v <ssh-dir>/id_ed25519.pub:/etc/cephforge/ssh/id_ed25519.pub:ro,z \
    -v <run-dir>:/var/cephforge/run:z \
    --entrypoint sleep \
    cephforge:<tag> infinity
```

Run any `cephforge` command in it, with the arguments of the `cluster deploy`
example above:

```bash
podman exec -it cephforge cephforge cluster deploy --help
podman exec -it cephforge cephforge cluster deploy <options>
```

- `CEPHFORGE_CONFIG` is set for every `podman exec`; pass `--ssh-private-key`,
  `--log-dir` and `--output-cluster-conf` as in the example above.
- To start a long run in the background and follow its log:
  `podman exec cephforge sh -c 'nohup cephforge cluster deploy <options>
  > /var/cephforge/run/deploy.log 2>&1 &'`, then
  `podman exec cephforge tail -f /var/cephforge/run/deploy.log`.
- `sleep` runs as PID 1 and ignores SIGTERM, so `podman stop` waits for its
  timeout: use `podman stop -t 5 cephforge`, then `podman rm cephforge`.
- Anyone who can `podman exec` into the container can read the mounted
  configuration and key: remove the container when you are done.

## Related

- [Deployment](../../deploy/README.md): the files under `deploy/` and the
  platforms that run this image, such as
  [OpenShift](../../deploy/openshift/README.md) (a Pod, a ServiceAccount and
  the Secrets).
- [Configuration](../configuration/README.md): the schema of the mounted
  configuration file and how it resolves.
- [Cluster](../cluster/README.md): the options of `cephforge cluster deploy`.
- [Provision](../provision/README.md): the options shared with
  `cephforge provision up`, including `--log-dir`.
