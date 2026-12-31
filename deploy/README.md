# Deployment

Files to run cephforge in a container and on a container platform, so that
`cephforge provision` and `cephforge cluster deploy` run the same way on a
workstation or in a pod in a tenant namespace.

The image, how to build it and a `podman run` example are described in the
[Container image guide](../docs/container/README.md).

## Layout

Everything in this directory is deployment material; nothing here is part of
the Python package.

| File | Contents |
| --- | --- |
| [`Containerfile`](Containerfile) | The image, built with the repository root as the build context. |
| [`Containerfile.containerignore`](Containerfile.containerignore) | Files kept out of the build context (read by Podman). |
| [`Containerfile.dockerignore`](Containerfile.dockerignore) | The same list for Docker; keep the two files identical. |

Each platform has its own directory, listed under
[Available deployments](#available-deployments).

## Format

A platform directory holds plain manifests and a `README.md` with the steps
to build, push and apply them:

```
deploy/<platform>/
  README.md             prerequisites, quick start, settings, clean-up
  serviceaccount.yaml   identity of the run
  secret-<name>.yaml    shape of a Secret; placeholders only, never applied
  pod.yaml              the pod that cephforge commands run in
```

The rules every manifest follows (placeholders only, secrets mounted
read-only, a hardened non-root run) are in the
[deploy templates](../templates/deploy/README.md#rules-for-every-deployment).
`tests/unit/test_deploy_examples.py` checks the `Containerfile` and every
manifest below this directory.

## Available deployments

| Directory | Runs | Guide |
| --- | --- | --- |
| [`openshift/`](openshift/) | A `Pod` to `oc exec` cephforge commands in | [OpenShift](openshift/README.md) |

## Adding a deployment

- Start from the [deploy templates](../templates/deploy/README.md) and work
  through their
  [checklist](../templates/deploy/README.md#checklist-for-a-new-deployment).
- Put the files in a new directory named after the platform and add a row to
  the table above.
