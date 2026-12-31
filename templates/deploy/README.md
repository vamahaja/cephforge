# Deploy templates

Templates for the files under `deploy/`: the manifests and the guide of one
platform on which cephforge runs as a container. Copy one, fill it in,
delete what does not apply.

The relative links inside a template are written for its **destination**
(`deploy/<platform>/`), not for its place here, so they resolve once the
file is copied.

| Template | Produces |
| --- | --- |
| [platform-guide.md](platform-guide.md) | `deploy/<platform>/README.md` |
| [pod.yaml](pod.yaml) | `deploy/<platform>/pod.yaml` |

The layout and the shared files are documented in the
[deploy README](../../deploy/README.md); these templates are the skeletons,
that page is the reference. The `Containerfile` is shared by every platform
and has no template.

## Rules for every deployment

1. **Placeholders only.** The image is `registry.example.com/...:<tag>`;
   values the reader supplies are `<angle-brackets>`; hosts are `*.invalid`
   or `example.com`. A `secret-*.yaml` shows the shape of a Secret and is
   never applied: the real one is created from a file kept outside the
   repository.
2. **Nothing secret in a manifest, an environment variable or an
   argument.** Configuration and keys are Secrets mounted read-only, key
   files with mode 0400, and the run reads them through `CEPHFORGE_CONFIG`
   and `--ssh-private-key`.
3. **Hardened run.** `runAsNonRoot`, `readOnlyRootFilesystem`, no privilege
   escalation, all capabilities dropped, the `RuntimeDefault` seccomp
   profile, and CPU and memory requests and limits. Only the log directory,
   the output directory and `/tmp` are writable.
4. **One image.** A platform runs the image of
   [`deploy/Containerfile`](../../deploy/Containerfile), whatever UID the
   platform assigns, in group 0; add a second `Containerfile` only when the
   platform cannot run that image.
5. **Sections keep their name and their order** in the guide, as for the
   [documentation templates](../docs/README.md): drop a section that does
   not apply, never rename one.
6. **Every claim is checkable.** Names, paths, mount points and arguments in
   the guide match the manifests and the CLI.

## Checklist for a new deployment

- [ ] Copied [platform-guide.md](platform-guide.md) to
      `deploy/<platform>/README.md` and [pod.yaml](pod.yaml) to
      `deploy/<platform>/pod.yaml`, and removed every `<!-- -->` comment.
- [ ] Named the directory after the platform, in lower case.
- [ ] Every section of the guide is filled in or deleted, in order.
- [ ] Added `serviceaccount.yaml` and `secret-<name>.yaml` files if the run
      needs them; they hold placeholders only. Every file in the guide's
      "Directory layout" table exists; delete the rows of those that do not.
- [ ] Added a row to the "Available deployments" table of the
      [deploy README](../../deploy/README.md#available-deployments).
- [ ] Linked the guide from the
      [root README](../../README.md) or the
      [Container image guide](../../docs/container/README.md).
- [ ] Ran `uv run pytest tests` and
      `uv run yamllint -d relaxed --no-warnings .`.
