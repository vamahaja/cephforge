# Documentation templates

Templates for the guides under `docs/`. Copy one, fill it in, delete what
does not apply.

The relative links inside a template are written for its **destination**
(`docs/<name>/README.md`), not for its place here, so they resolve once
the file is copied.

## Which template

| New page | Template | Lives in |
| --- | --- | --- |
| A CLI tool and its commands (`provision`, `cluster`, `manifest`) | [tool-guide.md](tool-guide.md) | `docs/<tool>/README.md` |
| A provider (`ibmc`, `ocpvirt`, `onecloud`) | [provider-guide.md](provider-guide.md) | `docs/<provider>/README.md` |
| A file format or artifact (cluster conf, topologies, OS configs) | [reference-guide.md](reference-guide.md) | `docs/<artifact>/README.md`, `conf/<kind>/README.md` or `topologies/README.md` |

The directory name is the value the user types: `--provider ocpvirt` ->
`docs/ocpvirt/`, `cephforge manifest ...` -> `docs/manifest/`.

## Rules for every guide

1. **Sections keep their name and their order.** Drop a section that does
   not apply; never rename one and never insert a new top-level section
   between two template sections. A reader (or an agent) that knows one
   guide then knows all of them.
2. **State a fact once.** The configuration file resolution rules, the
   unified schema and the SSH behaviour live in one page each; link to
   them instead of restating them. A guide only lists the *sections of the
   schema its own tool reads*.
3. **Tables, not prose, for anything enumerable.** Options, keys,
   precedence, exit codes and inventories are tables with the column
   headers the templates give, so the same column means the same thing
   everywhere.
4. **Every claim is checkable in the code.** Defaults, limits, waits and
   exit codes must match the implementation; cite the behaviour, not the
   intention. If it is not implemented yet, leave it out.
5. **Placeholders only.** `<angle-brackets>` for values the reader
   supplies; hosts are `*.invalid` or `example.com`; never a real
   hostname, token, key or IP (documentation ranges such as
   `192.0.2.0/24` are fine). `tests/unit/test_conf_examples.py` enforces
   this for every YAML file under `docs/`.
6. **Wrap at 79 columns**, except table rows and code blocks, which stay
   on one line.
7. **Relative links only**, and they must resolve from the file they are
   in: `../provision/README.md#up`, not an absolute path or a URL to the
   forge.

## Checklist for a new guide

- [ ] Copied the right template and removed every `<!-- -->` comment.
- [ ] Every section of the template is filled in or deleted, in order.
- [ ] Added a row to the [layout table](../../docs/README.md#layout) of
      the docs index, in alphabetical order.
- [ ] Linked the guide from the places that send the reader to it: the
      [root README](../../README.md) table if it is a new tool, and the
      guides that mention the feature.
- [ ] Any example file sits next to the guide as `cred-example.yaml` or
      `config-example.yaml`, holds placeholders only, and is referenced
      from the guide.
- [ ] Ran the checks: `uv run pytest tests` and
      `uv run yamllint -d relaxed --no-warnings .`.
