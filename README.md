# kernel

The ARC kernel — repo/project name is `kernel`; the Python package it
provides is `arc` (flat layout, no `src/`). This is what every project's
`arc.<capability>` namespace is ultimately built on.

```
arc/                # this repo
├── pyproject.toml      # name = "arc-kernel" (distribution — "arc" was taken
│                          on PyPI), packages = ["arc"]
├── README.md
├── LICENSE
├── .gitignore
└── arc/                # the actual package — `import arc`
    ├── __init__.py
    ├── cli.py           # the `arc` command: init, install, build, settings, plugin
    ├── registry.py
    ├── settings.py
    └── secrets.py
```

## Two-tier install model (mirrors frappe-bench / bench)

1. **Bootstrap globally, once** — either `pip install arc-kernel` (or
   `pipx install arc-kernel` / `uv tool install arc-kernel`, both preferred
   over a bare `pip install` for a CLI tool) from PyPI, or
   `uv tool install --editable .` from a local clone of this repo if you're
   working on the kernel itself. Either way you get the `arc` command
   anywhere on your machine.
2. **Per project** — `arc init` clones THIS repo into `<project>/arc/` and wires
   up a uv workspace. From then on, use `<project>/.venv/bin/arc` for project
   commands — that copy is pinned to the exact commit this project was built
   against, independent of the global bootstrap CLI's version.

Note: inside a scaffolded project you'll see `project/arc/arc/` — the outer
`arc/` is this project's kernel *slot* (a workspace member, named the way
`apps/frappe` names its slot in a bench); the inner `arc/` is the actual
Python package. Two different things, same name for a real reason — not
duplication.

## Commands

```bash
arc init [project_name] --kernel-repo <git-url-or-path> [--kernel-branch main] [--env dev]
arc install <git-url> [--branch BRANCH] [--name NAME]
arc build [-p/--plugin NAME] [--no-lock]
arc settings get <key> [--reveal]
arc settings list [--secrets]
arc settings set <key> <value> [--secret]
arc settings delete <key>
arc settings access-log [--key K] [--limit N]
arc plugin list
arc plugin enable <name>
arc plugin disable <name>
```

`ARC_KERNEL_REPO` env var can be set once so `--kernel-repo` doesn't need to
be typed on every `arc init`.

**Secrets are CLI-only.** `arc settings list` shows ordinary settings and never
a secret; `arc settings list --secrets` shows only secrets, with every value
masked (`********`); `arc settings get <key> --reveal` is the one way to see a
secret's value, and each reveal is recorded (who, which key, when) and read
back with `arc settings access-log`. The admin console neither lists, reveals,
creates nor edits a secret.

## Plugin manifest format

Every plugin repo has, at its root:

```toml
# plugin.toml — ARC-specific metadata only
[plugin]
name = "pgdb"
title = "PgDB"               # optional: what people see instead of the name (at most 20 characters)
description = "The PostgreSQL connection pool and schema engine."   # optional: one line, shown under the title
version = "0.1.0"
capability = "pgdb"          # exported as arc.<capability> at boot
requires = []
optional_requires = ["redix"]
```

`title` and `description` are optional and only ever shown to people (the admin
console's Health page). Without a title, ARC makes one from the name: `_` and `-` become
spaces and each word starts with a capital, so `payroll_management` is shown as
`Payroll Management`. A title is cut to 20 characters (a default one at a whole word).
`arc new-plugin <name>` asks for both (`--title` and `--description` skip the questions).

A plugin may also keep a logo in its root folder: `<name>.svg`, `.png`, `.jpg`, `.jpeg` or `.webp`
(for example `filer.png`), or `logo.<same>` when there is none by that name. The Health page shows it
on the plugin's card. It must be a plain file (not a link) of at most 256 KB.

```toml
# pyproject.toml — standard Python packaging; real dependencies live HERE
[project]
name = "pgdb"
dependencies = ["asyncpg>=0.29"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
```

Following this same kernel's convention, plugin packages should also use a
flat layout (`pgdb/pgdb/__init__.py` inside the plugin's own repo, not
`pgdb/src/pgdb/`) — same reasoning, same fix, applied consistently.
