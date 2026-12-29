<!--
Template: a file format or artifact (a cluster conf, a topology, an OS
configuration, a provider configuration).

Copy to docs/<artifact>/README.md for a file the tools WRITE, or to
<dir>/README.md next to the files for a directory of inputs the tools
READ (conf/os/, conf/providers/, topologies/).

Keep the sections below in this order. Delete a section that does not
apply; do not rename one. Delete every comment like this one.
Read templates/docs/README.md before you start.
-->

# <Artifact>

<!-- One paragraph: which command writes the file or reads it, and with
which option. Link to the example or to the directory. -->

`cephforge <command> --<option> <path>` <writes / reads> <what>.
[This example file](<name>-example.yaml) shows <what it corresponds to>.

## Format

<!-- A minimal, valid skeleton first, then the key table. The skeleton
shows the nesting; the table carries the rules. -->

```yaml
apiVersion: cephforge.io/v1alpha1
kind: <Kind>
metadata:
  name: <name>
spec:
  <key>: <value>
```

| Key | Required | Description |
| --- | --- | --- |
| `apiVersion` | Yes | Schema version (`cephforge.io/v1alpha1`). |
| `kind` | Yes | `<Kind>`. |
| `<path.to.key>` | Yes | <Type, accepted values, and what it controls.> |
| `<path.to.key>` | No | <...> Default `<value>`. |

<!-- Document EVERY key the code requires, including the top-level ones
that are easy to forget because the example shows them without comment.
A reader must be able to write a valid file from this table alone. -->

## Rules

<!-- The constraints that are not obvious from the table: what validation
rejects, what is normalised, what is mutually exclusive, which keys are
validated but unused by some commands, and the file mode. -->

- <...>
- Validation failures never include the file content in the message.

## Available <files>

<!-- Inventory table. A unit test enforces that it matches the files on
disk, so add a row in the same change that adds a file. Delete this
section for a file the tools write. -->

| File | <Dimension> | <Dimension> |
| --- | --- | --- |
| [`<dir>/<name>.yaml`](<dir>/<name>.yaml) | <...> | <...> |

## Adding a <thing>

<!-- The checklist a contributor or an agent follows. Name the test that
will fail if a step is skipped. Delete for a file the tools write. -->

- Put the file in <which directory, and when to create a new one>.
- Name it `<the naming rule>`, e.g. `<example>`.
- Use placeholders only; never commit credentials, keys or real
  hostnames.
- Add a row to the table above. `tests/unit/<test file>.py` validates
  every file below this directory.

## Commands

<!-- The end-to-end commands that produce, re-create or consume the
file, in the order a user needs them. Delete when the guide is only a
format reference. -->

```bash
uv run cephforge <command> ...
```

## Related

- [<Guide>](../<dir>/README.md): <why the reader would go there>.
