# cephforge on OpenShift

Run cephforge in an OpenShift `Pod` that you work in: the pod only sleeps and
you start `cephforge` commands in it with `oc exec`, so you choose the
command and its options each time. The manifests are plain YAML with
placeholders only; the configuration and the SSH key are Kubernetes Secrets
that you create from files kept outside this repository.

## Prerequisites

- **OpenShift** cluster and **`oc`** installed; you must be logged in
  (`oc whoami` succeeds).
- **Permissions** in the target namespace to create ServiceAccounts, Secrets
  and Pods, and to run `oc exec` in the pod.
- **`podman`** (or another OCI builder) to build the image from the
  [Containerfile](../Containerfile), and **`envsubst`** (from `gettext`) to
  put the image name in [pod.yaml](pod.yaml).
- A **registry** the cluster can pull from, for example the OpenShift internal
  registry.
- A **cephforge configuration file** in the
  [unified schema](../../docs/configuration/README.md), with the
  `provider.ocpvirt.token` of a ServiceAccount that can create VMs,
  DataVolumes and Secrets in the tenant namespace, and an **SSH key pair** for
  `cephuser`. Keep both outside the repository (mode 0600).
- Network reachability from the pod to the OpenShift API and to the VMs it
  creates. The manifests do not provide it.

## Directory layout

| File | Purpose |
|------|---------|
| [serviceaccount.yaml](serviceaccount.yaml) | ServiceAccount `cephforge` of the pod |
| [secret-config.yaml](secret-config.yaml) | Template of the Secret `cephforge-config` (placeholders only) |
| [secret-ssh-key.yaml](secret-ssh-key.yaml) | Template of the Secret `cephforge-ssh-key` (placeholders only) |
| [secret-credentials.yaml](secret-credentials.yaml) | Template of the optional Secret `cephforge-credentials`, the file for `--credentials` (placeholders only) |
| [pod.yaml](pod.yaml) | Pod `cephforge`, which sleeps until you run a command in it |

There is no Role or RoleBinding. cephforge reaches the cluster API with
`provider.ocpvirt.token` from the configuration Secret, not with the token of
the pod, so the pod needs no API permission and the ServiceAccount token is not
mounted (`automountServiceAccountToken: false`). Add a Role only if you change
cephforge to use the in-cluster identity.

## Quick start

1. Build and push the image (example using the OpenShift internal registry):

   ```bash
   export CEPHFORGE_IMAGE=<registry>/<namespace>/cephforge:<tag>
   podman build -f deploy/Containerfile -t "$CEPHFORGE_IMAGE" .
   podman push "$CEPHFORGE_IMAGE"
   ```

2. Select the namespace and create the ServiceAccount:

   ```bash
   oc project <namespace>
   oc apply -f deploy/openshift/serviceaccount.yaml
   ```

3. Create the Secrets from files outside the repository. Do not apply the
   `secret-*.yaml` templates: they only show the shape of the Secrets.

   ```bash
   oc create secret generic cephforge-config \
     --from-file=cephforge.yaml="$HOME/secrets/cephforge.yaml"
   oc create secret generic cephforge-ssh-key \
     --from-file=id_ed25519="$HOME/secrets/id_ed25519" \
     --from-file=id_ed25519.pub="$HOME/secrets/id_ed25519.pub"
   ```

   To pass `--credentials` as well, create the optional Secret too; the pod
   starts without it:

   ```bash
   oc create secret generic cephforge-credentials \
     --from-file=credentials.yaml="$HOME/secrets/credentials.yaml"
   ```

4. Apply [pod.yaml](pod.yaml) with the image of step 1 (`CEPHFORGE_IMAGE`
   must be exported) and wait until it is ready:

   ```bash
   envsubst '${CEPHFORGE_IMAGE}' < deploy/openshift/pod.yaml | oc apply -f -
   oc wait --for=condition=Ready pod/cephforge
   ```

5. Run a command in the pod, for example the help of `cluster deploy`:

   ```bash
   oc exec -it pod/cephforge -- cephforge cluster deploy --help
   ```

## Running commands

Every `cephforge` command and option works in the pod; the options are those
of the [Cluster](../../docs/cluster/README.md) and
[Provision](../../docs/provision/README.md) guides. The topology and OS
configurations of the image are under `/workspace`. Write the log and the
cluster conf under `/var/cephforge/run`:

```bash
oc exec -it pod/cephforge -- cephforge cluster deploy \
  --topology /workspace/topologies/minimal/4node-3mon-2osd-1client.yaml \
  --provider ocpvirt \
  --os-conf /workspace/conf/os/ocpvirt/rhel-9-latest.yaml \
  --env <name> \
  --ssh-private-key /etc/cephforge/ssh/id_ed25519 \
  --credentials /etc/cephforge/credentials/credentials.yaml \
  --output-cluster-conf /var/cephforge/run/cluster-conf.yaml \
  --log-dir /var/cephforge/run/logs \
  --flavor redhat --release 9.1 --build latest \
  -c ocpvirt_namespace=<namespace>
```

Leave out `--credentials` if you did not create the `cephforge-credentials`
Secret. How the file is overlaid on the configuration is described in the
[Configuration guide](../../docs/configuration/README.md).

To start a long run in the background and follow its log:

```bash
oc exec pod/cephforge -- sh -c 'nohup cephforge cluster deploy <options> \
  > /var/cephforge/run/deploy.log 2>&1 &'
oc exec pod/cephforge -- tail -f /var/cephforge/run/deploy.log
```

Copy the results out of the pod:

```bash
oc cp <namespace>/cephforge:/var/cephforge/run/cluster-conf.yaml ./cluster-conf.yaml
```

To use your own topology or OS configuration, copy it into the writable run
directory and pass that path:

```bash
oc cp ./my-topology.yaml <namespace>/cephforge:/var/cephforge/run/my-topology.yaml
```

## What gets created

| Resource | Name | Purpose |
|----------|------|---------|
| ServiceAccount | `cephforge` | Identity of the pod, no API access |
| Secret | `cephforge-config` | Key `cephforge.yaml`, mounted at `/etc/cephforge/config` |
| Secret | `cephforge-ssh-key` | Keys `id_ed25519` and `id_ed25519.pub`, mounted at `/etc/cephforge/ssh` |
| Secret (optional) | `cephforge-credentials` | Key `credentials.yaml`, mounted at `/etc/cephforge/credentials` |
| Pod | `cephforge` | Runs `sleep infinity` in place of the image entrypoint |

## Pod settings

| Setting | Value | Notes |
|---------|-------|-------|
| `image` | `${CEPHFORGE_IMAGE}` | Read from the environment by `envsubst` when you apply the file; applied without `envsubst`, the pod does not start because `${CEPHFORGE_IMAGE}` is not an image name |
| `command` | `sleep infinity` | Replaces the entrypoint `cephforge` so that the pod keeps running |
| `CEPHFORGE_CONFIG` | `/etc/cephforge/config/cephforge.yaml` | Configuration mounted from the Secret; commands run with `oc exec` inherit it |
| SSH key | `/etc/cephforge/ssh/id_ed25519` | Pass it with `--ssh-private-key`; the `.pub` file next to it is the default public key |
| Credentials | `/etc/cephforge/credentials/credentials.yaml` | Pass it with `--credentials`; the volume is `optional: true`, so the pod starts without the Secret |
| Run directory | `/var/cephforge/run` | `emptyDir` for `--log-dir` and `--output-cluster-conf` |
| `restartPolicy` | `Always` | The container restarts if it stops; the `emptyDir` content is kept until the pod is deleted |
| `terminationGracePeriodSeconds` | `5` | `sleep` is PID 1 and ignores SIGTERM, so the pod is killed after this wait |

The `emptyDir` volumes (and `/tmp`) are deleted with the pod: copy the cluster
conf out with `oc cp` before you delete it, or mount a PersistentVolumeClaim
in place of `run`.

## Security settings

The pod runs as a non-root user (any UID the namespace assigns, group 0) with
`runAsNonRoot: true`, `readOnlyRootFilesystem: true`,
`allowPrivilegeEscalation: false`, all capabilities dropped and the
`RuntimeDefault` seccomp profile. The Secrets are mounted read-only with
`defaultMode: 0400`. No secret value is in an environment variable or in the
manifests. The Secrets stay mounted for as long as the pod exists, and anyone
who may run `oc exec` in the pod can read them: delete the pod when you are
done, and grant `pods/exec` only to the users who need it.

## Managing the pod

```bash
oc get pod -l app.kubernetes.io/name=cephforge
oc delete pod cephforge
envsubst '${CEPHFORGE_IMAGE}' < deploy/openshift/pod.yaml | oc apply -f -
```

**Remove everything:**

```bash
oc delete pod,serviceaccount,secret -l app.kubernetes.io/name=cephforge
```

Systems that the runs created are not deleted by removing the pod; use
`cephforge provision destroy` for them.
