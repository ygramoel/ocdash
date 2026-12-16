# Per-project configuration

> **Note:** this describes the current behaviour. A redesign that moves the
> effective Fence policy off the project directory and makes every
> policy-feeding file non-writable by the agent is described in
> [`design-host-side-policy.md`](design-host-side-policy.md).

By default there is one shared configuration and every project uses it:

- **Fence:** `~/.config/fence/fence.jsonc` — which folders, domains and commands
  are allowed.
- **OpenCode:** `~/.config/opencode/opencode.jsonc` — models, permissions and
  providers.

Sometimes a single project needs more: access to a folder shared with a few
other projects, or an extra web domain. You can add that per project with config
files in the project directory, without editing the shared ones. ocdash runs
Fence and OpenCode with the project as the working directory, so both look in the
project first.

## Doing it from ocdash

You rarely need to edit anything by hand.

- **Dashboard.** Every project has a **Config** button. It lists that project's
  extra read folders, write folders and web domains and lets you add or remove
  them. Saving writes two files: the Fence policy and the OpenCode permissions
  derived from it (see below). **Verify** runs `fence config show` for the
  project and shows the resolved `filesystem` and `network` plus the project's
  `opencode.json`, so you can see exactly what will apply. Changes to the Fence
  half apply when the project's server restarts: **Stop**, then **Open**.
- **Command line.** `ocweb.py` (browser) and `octui.py` (terminal) take the same
  repeatable flags:

  ```sh
  ocweb.py --allow-read ~/shared/reference-data \
           --allow-write ~/shared/scratch \
           --allow-domain docs.example.com ~/projects/myapp
  ```

  Later runs add to what is already there rather than replacing it.

Both write two files. `<project>/fence.json` begins with `"extends": "@base"` so
your shared config is preserved. The tool only rewrites a file it created. If you
prefer comments or full manual control, create a `fence.jsonc` instead: Fence
prefers it, and then the tool leaves the project alone (the dashboard shows a
warning when that happens). The same entries are also mirrored into OpenCode's
own permission layer as `<project>/opencode.json`, described in the next section.
Neither the dashboard nor the command-line launchers (`ocweb.py`, `octui.py`)
ever touch your shared `~/.config/fence/fence.jsonc` or
`~/.config/opencode/opencode.jsonc`.

## The `fence.json` file (manual editing)

If you would rather edit by hand, the format is below.

Fence reads the nearest `fence.jsonc`/`fence.json` in the current directory or a
parent, and otherwise falls back to `~/.config/fence/fence.jsonc`. So a file
named `fence.jsonc` in your project directory applies to that project.

**Important:** a project config does *not* automatically merge with your shared
one — the nearest file wins, and your shared settings would be ignored. That is
why the file the tool writes (and the example here) starts with
`extends: "@base"`, which means "my normal user config". If you have no user
config, `@base` uses Fence's built-in defaults.

Create `<project>/fence.jsonc` (or `fence.json`, as the tool writes):

```jsonc
{
  // Inherit ~/.config/fence/fence.jsonc, then add the rules below.
  "extends": "@base",

  "filesystem": {
    // A folder shared with a few projects, read-only.
    "allowRead": ["~/shared/reference-data"],
    // A folder the agent may also write to.
    "allowWrite": ["~/shared/scratch"]
  },

  "network": {
    // Extra web access for this project only.
    "allowedDomains": ["docs.example.com", "*.example.org"]
  }
}
```

How the merge works: list fields such as `allowRead`, `allowWrite` and
`allowedDomains` are **appended and deduplicated**, so you only add what is
missing and never repeat the base. Boolean and enum fields follow "override
wins" rules; see Fence's configuration reference for the exact semantics.

Notes:

- `allowRead` grants read, execute and directory listing; `allowWrite` grants
  read and write. `denyRead`/`denyWrite` take precedence over both.
- `~` is expanded to your home directory.
- Paths are as the sandbox sees them; `"."` is the project directory.

### Other ways to extend

- Another file: `"extends": "./base.json"` (relative to the config file) or an
  absolute path such as `"/etc/fence/company-base.json"`.
- A built-in template: `"extends": "code"`.

### Verify it

The dashboard's **Verify** button runs this for you. Otherwise, confirm the
merged result from a normal terminal on the host — not from inside the agent:

```sh
cd /path/to/project
fence config show | jq '.filesystem, .network'
```

`fence config show` prints the inheritance chain to stderr and the resolved
config to stdout. If `@base` did not find your user config, the chain says so;
fix that before relying on the project file.

## OpenCode: the same access at the application layer

Fence is the security boundary, but OpenCode has its own permission rules too,
and the agent's file tools (read, write, edit) go through them **before** Fence
is consulted — Fence only sees the shell tool (through the Fence plugin) and the
filesystem below OpenCode. A folder Fence allows is still refused unless
OpenCode agrees. The dashboard and the `ocweb.py` / `octui.py`
`--allow-read` / `--allow-write` / `--allow-domain` flags therefore write a
second, derived file, `<project>/opencode.json`, from the same entries:

- a read folder becomes an `external_directory` allow,
- a write folder becomes an `external_directory` allow and an `edit` allow
  (the shared config leaves `edit` at `ask`),
- a web domain becomes a `webfetch` allow.

You do not normally write it by hand. If you prefer comments or full manual
control, create `<project>/opencode.jsonc` instead: OpenCode prefers it over
`opencode.json` — exactly as Fence prefers `fence.jsonc` over `fence.json` — and
then the tool leaves that project's OpenCode config alone and the dashboard warns.

### How the two files combine

Verified on OpenCode 2.3.0:

- A project's `permissions` are **merged with** the shared config's, not
  substituted for them: the shared rules stay in force.
- A project rule **wins** for the path or URL it names. In particular it
  overrides the shared `external_directory: * deny` (and the shared
  `edit`/`webfetch` `ask`), so the exception belongs in the *project* file, not
  the global one.

**This is behaviour, not a documented guarantee**: the public permissions
documentation is unclear on it and does not match what was measured here. Treat
it as something to re-verify after an OpenCode upgrade — the dashboard's
**Verify** button shows the resolved Fence config *and* the project's
`opencode.json` for exactly that reason.

### Applying a change

The Fence half is read when the sandbox starts, so **Stop**, then **Open** the
project. The OpenCode half can be reloaded in place instead, without a restart:
`opencode reload` (or `opencode reload --server <url>` for a running server).
Because a folder or domain grant touches both halves, the restart is still the
simple rule of thumb. See <https://opencode.ai/docs/permissions/> for the rules.

## Keeping project configs out of version control

Project config files often contain personal paths such as `~/shared/...`, which
other people do not need. If the project is shared, add `fence.json`,
`fence.jsonc`, `opencode.json` and `opencode.jsonc` to its `.gitignore` (ocdash
does not add them for you), or keep the personal parts in your shared config and
let the project file hold only what is genuinely project-specific.
