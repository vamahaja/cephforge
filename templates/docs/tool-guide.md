<!--
Template: a CLI tool and its commands. Copy to docs/<tool>/README.md.

<tool>    the word the user types: cephforge <tool> <command>
<Tool>    the same word, capitalised, as the H1

Keep the sections below in this order. Delete a section that does not
apply; do not rename one. Delete every comment like this one.
Read templates/docs/README.md before you start.
-->

# <Tool>

<!-- One paragraph: what the tool does, what it needs, and what it does
NOT do. Name the commands. No options here. -->

`cephforge <tool>` <does what>. <What it never does, e.g. "It only reads;
nothing is created or changed." or "Systems are never deleted.">

## Commands

| Command | Purpose |
| --- | --- |
| [`<tool> <command>`](#<command>) | <One line.> |
| [`<tool> <other>`](#<other>) | <One line.> |

<!-- One `## <Command>` section per command, in the order of the table.
Each one repeats the same four sub-parts: synopsis, options, what it
does, custom config keys. -->

## <Command>

```
uv run cephforge <tool> <command> \
    --required-option <value> \
    [--optional-option <value>]
```

| Option | Required | Default | Description |
| --- | --- | --- | --- |
| `--...` | Yes | | <What it selects, and the accepted values.> |
| `--...` | No | `<value>` | <...> |

<!-- Only the options of this command. Do not document the shared
--config, --credentials, --log-* options here: link to the sections
below. Keep "Default" empty for required options. -->

`--config` and `--credentials` resolve as described under
[Configuration](#configuration). `--log-level`, `--log-dir` and
`--disable-console-log` are described under [Logging](#logging).

### What it does

1. <Validation that happens before anything is created or changed.>
2. <The steps, in the order they run, with the waits and retries that a
   reader would otherwise think are a hang.>
3. <What is written, and when.>

### Custom config keys (`-c key=value`)

<!-- Delete this sub-section when the command takes no -c keys. -->

| Key | Default | Description |
| --- | --- | --- |
| `<key>` | `<value>` | <...> |

<!-- Provider-specific -c keys belong in the provider guide, not here.
Link to them: "see the [OCP Virtualization guide](../ocpvirt/README.md)". -->

## Configuration

<!-- Only the sections of the unified schema THIS tool reads. Never
restate the --config / CEPHFORGE_CONFIG / ~/.cephforge.yaml precedence;
link to the one page that owns it. -->

| Section | Used for |
| --- | --- |
| `provider.<name>` | <...> |
| `<section>` | <...> |

The file is resolved as described in the
[provision guide](../provision/README.md#configuration-schema). See
[`config-example.yaml`](config-example.yaml) <!-- if the guide ships one -->.

## Outputs

<!-- Every file or resource the tool leaves behind: the path, the mode,
and the condition under which it is written. Delete when the tool writes
nothing but logs. -->

| Output | When | Notes |
| --- | --- | --- |
| `--output-...` | <...> | <Mode, whether it can overwrite, what it holds.> |

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | <...> |
| 1 | <The run failed.> |
| 2 | <Usage or validation error; nothing was created.> |
| 130 | <Interrupted (Ctrl-C).> |

## Logging

<!-- One paragraph: where the log goes, its mode, and what is masked. -->

## Failure behaviour

<!-- What survives a failure or a Ctrl-C, how the user finds it (the run
id, the summary, the log file) and the command that cleans it up. Delete
for a read-only tool. -->

## Related

- [<Guide>](../<dir>/README.md): <why the reader would go there>.
