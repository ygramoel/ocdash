# Per-project configuration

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

## Fence: add folders and domains for one project

Fence reads the nearest `fence.jsonc`/`fence.json` in the current directory or a
parent, and otherwise falls back to `~/.config/fence/fence.jsonc`. So a file
named `fence.jsonc` in your project directory applies to that project.

**Important:** a project config does *not* automatically merge with your shared
one — the nearest file wins, and your shared settings would be ignored. To keep
inheriting the shared config, start the project file with `extends: "@base"`.
`@base` means "my normal user config". If you have no user config, `@base` uses
Fence's built-in defaults.

Create `<project>/fence.jsonc`:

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

Always confirm the merged result before trusting a new rule. From a normal
terminal on the host — not from inside the agent:

```sh
cd /path/to/project
fence config show | jq '.filesystem, .network'
```

`fence config show` prints the inheritance chain to stderr and the resolved
config to stdout. If `@base` did not find your user config, the chain says so;
fix that before relying on the project file.

## OpenCode: allow the same access at the application layer

Fence is the security boundary, but OpenCode has its own permission rules too.
If OpenCode denies something that Fence would allow, the agent still cannot use
it. Two actions matter for this:

- `external_directory` — any path outside the project. The example global config
  denies `external_directory` for everything, so a shared folder must be allowed
  here as well.
- `webfetch` — the URL a fetch is made to.

Add the rules to the project's own `opencode.jsonc` (OpenCode merges the project
file over the global one; `.opencode/opencode.jsonc` works too):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "permissions": [
    { "action": "external_directory", "resource": "~/shared/reference-data/*", "effect": "allow" },
    { "action": "read", "resource": "~/shared/reference-data/*", "effect": "allow" },
    { "action": "edit", "resource": "~/shared/scratch/*", "effect": "allow" },

    { "action": "webfetch", "resource": "https://docs.example.com/*", "effect": "allow" }
  ]
}
```

Permission rules are ordered and the **last matching rule wins**. Ordering
between the global and project files is subtle: OpenCode appends global rules
after lower-priority ones, so a global `deny` can override a project `allow`.
Because the example global config permanently denies `external_directory`,
allowing a folder may require the exception in the *global* file rather than the
project one. Verify with a real read or fetch and adjust in whichever file wins.
See <https://opencode.ai/docs/permissions/> for the full rules.

(The `webfetch` resource is the full URL; a trailing `/*` covers that site's
paths.)

## Keeping project configs out of version control

Project config files often contain personal paths such as `~/shared/...`, which
other people do not need. If the project is shared, add `fence.jsonc` and
`opencode.jsonc` to its `.gitignore`, or keep the personal parts in your shared
config and let the project file hold only what is genuinely project-specific.
