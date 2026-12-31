# Templates

Starting points for the files a change adds to this repository. Copy one,
fill it in, delete what does not apply.

| Directory | Templates for |
| --- | --- |
| [deploy/](deploy/README.md) | The platform directories under `deploy/`: the guide and the Pod manifest of one platform. |
| [docs/](docs/README.md) | The guides under `docs/`, and the `README.md` of a directory of configurations. |
| [topologies/](topologies/README.md) | The cluster topologies under `topologies/`, passed with `--topology`. |

Still to be written, when one is first needed: templates for an OS
configuration (`conf/os/<provider>/`) and for a provider configuration
(`conf/providers/<provider>/`). Their formats are documented in
[conf/os/README.md](../conf/os/README.md) and
[conf/providers/README.md](../conf/providers/README.md).

This directory is not part of the package and nothing imports or reads it:
it exists so that the same kind of file looks the same everywhere, and so
that an agent adding one has the sections and the rules in front of it.

A template holds placeholders, including in its links, so a tool that
checks links or validates configurations has to skip `templates/` or
allow it to fail.

## Adding a kind of template

- Create a directory named after what the templates produce (`deploy/`,
  `docs/`, `topologies/`, and later for example `conf-os/`), with a `README.md`
  that says which template to pick, the rules every file of that kind
  follows, and a checklist.
- Add a row to the table above.
- Name a template after the kind of file it produces, e.g.
  `docs/provider-guide.md`.
- Keep the instructions inside the template in `<!-- -->` comments, so
  that filling it in means replacing the placeholders and deleting the
  comments.
- Use placeholders only; never a real hostname, token, key or id.
