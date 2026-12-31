<!--
Template: the guide of one deployment platform. Copy to
deploy/<platform>/README.md.

<Platform>   the platform's name as the reader says it (OpenShift)
<platform>   the directory name, in lower case (openshift)
<cli>        the command line tool of the platform (oc)

Keep the sections below in this order. Delete a section that does not
apply; do not rename one. Delete every comment like this one.
Read templates/deploy/README.md before you start.
-->

# cephforge on <Platform>

<!-- One paragraph: what object runs cephforge, how the reader starts
commands in it, and where the configuration and the key come from. Say that
the manifests hold placeholders only. -->

Run cephforge in a <Platform> `Pod` that you work in: the pod only sleeps and
you start `cephforge` commands in it with `<cli> exec`. The manifests are
plain YAML with placeholders only; the configuration and the SSH key are
Secrets that you create from files kept outside this repository.

## Prerequisites

<!-- Only what the reader must have BEFORE the quick start: the cluster, the
CLI, the permissions, the builder, the registry, the configuration file and
the SSH key pair, and what the manifests do NOT provide. -->

- **<Platform>** cluster and **`<cli>`** installed; you must be logged in.
- **Permissions** in the target namespace to create ServiceAccounts, Secrets
  and Pods, and to run `<cli> exec` in the pod.
- **`podman`** (or another OCI builder) to build the image from the
  [Containerfile](../Containerfile).
- A **registry** the cluster can pull from.
- A **cephforge configuration file** in the
  [unified schema](../../docs/configuration/README.md) and an **SSH key
  pair**. Keep both outside the repository (mode 0600).
- <What the manifests do not provide, e.g. network reachability.>

## Directory layout

| File | Purpose |
|------|---------|
| [serviceaccount.yaml](serviceaccount.yaml) | <Identity of the pod.> |
| [secret-config.yaml](secret-config.yaml) | Template of the Secret `<config-secret>` (placeholders only) |
| [secret-credentials.yaml](secret-credentials.yaml) | Template of the optional Secret `<credentials-secret>`, the file for `--credentials` (placeholders only) |
| [pod.yaml](pod.yaml) | Pod `<pod-name>`, which sleeps until you run a command in it |

<!-- State whether there is a Role or RoleBinding, and why or why not. -->

## Quick start

<!-- Numbered steps, each with one fenced command block: build and push,
create the namespace objects, create the Secrets from files outside the
repository (never apply a secret-*.yaml), edit and apply the pod, run a
first command in it. -->

1. Build and push the image:

   ```bash
   export CEPHFORGE_IMAGE=<registry>/<namespace>/cephforge:<tag>
   podman build -f deploy/Containerfile -t "$CEPHFORGE_IMAGE" .
   podman push "$CEPHFORGE_IMAGE"
   ```

2. Create the Secrets from files outside the repository. Do not apply the
   `secret-*.yaml` templates: they only show the shape of the Secrets.

3. Apply [pod.yaml](pod.yaml) with the image of step 1, for example
   `envsubst '${CEPHFORGE_IMAGE}' < pod.yaml | <cli> apply -f -`, and wait
   until it is ready.

4. Run a command in the pod, for example
   `<cli> exec -it pod/<pod-name> -- cephforge --help`.

## Running commands

<!-- How to start a cephforge command in the pod, where the run directory
is, how to keep a long run going, how to copy results out and custom files
in. Options must exist in the CLI; link to the guides instead of listing
them. -->

## What gets created

| Resource | Name | Purpose |
|----------|------|---------|
| ServiceAccount | `<name>` | <...> |
| Secret | `<config-secret>` | Key `cephforge.yaml`, mounted at `/etc/cephforge/config` |
| Secret (optional) | `<credentials-secret>` | Key `credentials.yaml`, mounted at `/etc/cephforge/credentials` |
| Pod | `<pod-name>` | Runs `sleep infinity` in place of the image entrypoint |

## Pod settings

<!-- Every environment variable, mount and field that the reader may change,
with its default as in pod.yaml. -->

| Setting | Value | Notes |
|---------|-------|-------|
| `image` | `${CEPHFORGE_IMAGE}` | Read from the environment by `envsubst` when you apply the file |
| `command` | `sleep infinity` | Replaces the entrypoint `cephforge` so that the pod keeps running |
| `CEPHFORGE_CONFIG` | `/etc/cephforge/config/cephforge.yaml` | Configuration mounted from the Secret; commands run with `<cli> exec` inherit it |
| Credentials | `/etc/cephforge/credentials/credentials.yaml` | Pass it with `--credentials`; the volume is optional, so the pod starts without the Secret |
| Run directory | `/var/cephforge/run` | <Volume used for `--log-dir` and `--output-cluster-conf`.> |

<!-- Say what happens to the output when the pod is deleted. -->

## Security settings

<!-- The context of pod.yaml in one paragraph; it must match the file. Say
who can read the Secrets while the pod exists. -->

The pod runs as a non-root user with `runAsNonRoot: true`,
`readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, all
capabilities dropped and the `RuntimeDefault` seccomp profile. Secrets are
mounted read-only with `defaultMode: 0400`. No secret value is in an
environment variable or in the manifests. The Secrets stay mounted for as
long as the pod exists, and anyone who may run `<cli> exec` in it can read
them.

## Managing the pod

<!-- How to list, re-create and remove what the quick start created, and
what a removal does NOT delete (the systems the runs created). -->

```bash
<cli> get pod -l app.kubernetes.io/name=cephforge
<cli> delete pod <pod-name>
```

Systems that the runs created are not deleted by removing the pod; use
`cephforge provision destroy` for them.
