# Per-project configuration

By default there is one shared configuration and every project uses it:

- **Fence:** `~/.config/fence/fence.jsonc` — which folders, domains and commands
  are allowed.
- **OpenCode:** `~/.config/opencode/opencode.jsonc` — models, permissions and
  providers.

Sometimes a single project needs more: access to a folder shared with a few
other projects, an extra web domain, or a command the shared policy blocks. A
project's extra access is kept **on the host**, per project — never in the
project directory. This matters for security: the agent can write the project
directory, so a policy file there would let it rewrite its own confinement. The
design and its rationale are in
[`design-host-side-policy.md`](design-host-side-policy.md).

## Where a project's configuration lives

For a project with id `<id>` (stored in `<project>/.opencode-local/project-id`):

| File | Purpose |
|------|---------|
| `~/.config/ocdash/projects/<id>/policy.jsonc` | **Your** extra access: read/write folders, web domains and command rules. Edit this. |
| `~/.config/ocdash/projects/<id>/fence.jsonc` | Generated. The effective Fence policy, passed with `fence --settings`. Do not edit. |
| `~/.config/ocdash/projects/<id>/enforced-policy.md` | Generated. A snapshot of the resolved policy, exposed to the sandbox read-only so the agent can read it. |
| `~/.config/ocdash/projects/<id>/project.json` | Metadata: the project path, the shared-domains flag, and any one-time migration. |

The generated policy starts with `extends: "@base"`, so it inherits your shared
Fence config, and adds a `denyWrite` list covering every file the agent could
otherwise use to influence the policy (`fence.json(c)`, `opencode.json(c)`,
`.opencode/opencode.json(c)`, `.ocdash/shared-domains.jsonc`). Because the
effective policy is passed with `--settings`, Fence does not read a project
`fence.json(c)` at all while ocdash runs it.

`policy.jsonc` is JSONC with **whole-line `//` comments only**. List items are
comma-separated, and a trailing comma is accepted. List fields are appended to
the base and deduplicated, so you only add what is missing:

```jsonc
{
  // Inherit ~/.config/fence, then add the rules below.
  "filesystem": {
    "allowRead":  ["~/shared/reference-data"],
    "allowWrite": ["~/shared/scratch"]
  },
  "network": {
    "allowedDomains": ["docs.example.com", "*.example.org"]
  },
  "command": {
    "deny":  ["npm publish"],              // block it in this project
    "allow": ["git push origin docs"]      // or permit one the base denies
  }
}
```

Command rules use Fence's semantics: `command.deny` blocks a command prefix in
this project, and `command.allow` permits one that would otherwise be denied —
including a `deny` from the shared config or from Fence's built-in list. Fence
checks `allow` before `deny`, so a project can carve a narrow exception out of a
strict global rule (allow `git push origin docs` even though the shared config
denies `git push`). Multi-token rules like these only reach the commands an
agent runs indirectly when the shared config sets `"runtimeExecPolicy": "argv"`
in its `command` section — see [`examples/fence.jsonc`](../examples/fence.jsonc).

An empty or missing `policy.jsonc` means "nothing extra". `~` is expanded, and
`"."` is the project directory. The catch-all domain `*` is refused by the
dashboard and the CLI; edit the file by hand if you really want it.

## Editing it

- **Dashboard.** Each project's **Config** button opens a dialog with:
  - an editable field showing the personal `policy.jsonc` (a commented template
    when the project has no entries yet), with its own **Open in editor** and
    **Save**;
  - a **Use shared domains** toggle and — when it is on, or the file exists — a
    second editable field for the committed `.ocdash/shared-domains.jsonc`, with
    its own **Open in editor** and **Save**; and
  - **Show resolved rules** — runs `fence config show --settings` and shows the
    resolved `filesystem`, `network`, `command` and the project's `opencode.json`.

  Each **Save** is enabled only when its field — or, for the shared-domains
  one, the **Use shared domains** toggle — has changed. **Open in editor** runs `$VISUAL`/`$EDITOR` (or `xdg-open`),
  waits for it to close, then refreshes that field. **Close** discards unsaved
  edits. These changes are host-side and apply when the server restarts
  (**Stop**, then **Open**); while a server runs with an older policy, the
  project's row says `policy changed — Stop, then Open to apply`. Saving the
  shared file writes it into the project, so commit it to share it with clones.
- **Command line.** `ocweb.py` (browser) and `octui.py` (terminal) take the same
  repeatable flags, which **append** to the host policy:

  ```sh
  ocweb.py --allow-read ~/shared/reference-data \
           --allow-write ~/shared/scratch \
           --allow-domain docs.example.com \
           --deny-command "npm publish" \
           --allow-command "git push origin docs" ~/projects/myapp
  ```

Both ways write the host `policy.jsonc`; changes to the Fence half apply when the
project's server restarts: **Stop**, then **Open**.

## Sharing domains through Git (opt-in)

A domain list can be shared with every clone of a project by committing it:

```
<project>/.ocdash/shared-domains.jsonc
```

```jsonc
// Domains this project may reach, shared with every clone.
{
  "allowedDomains": ["publications.europa.eu", "op.europa.eu"]
}
```

This is **opt-in and off by default**: the switch lives host-side in
`project.json` (set it with the dashboard's **Use shared domains** toggle), so a
clone cannot turn it on by itself. When it is off, the committed file is
ignored.

> **Think before you share access.** A committed permissions file moves the
> trust boundary to *every clone and every remote that feeds them*: a rogue
> clone or PR that adds a domain adds an egress path for the agent, and that can
> exfiltrate data from a confidential project. Only share domains when all the
> remotes are under your control, and review the file like code. Folder **paths**
> are deliberately *not* shareable — they are machine-specific and a shared
> `allowRead`/`allowWrite` can point at host secrets.

## OpenCode: the same access at the application layer

Fence is the security boundary, but OpenCode has its own permission rules too,
and the agent's file tools (`read`, `write`, `edit`) go through them **before**
Fence is consulted. A folder Fence allows is still refused unless OpenCode
agrees, so ocdash writes a derived `<project>/opencode.json` from the same
entries:

- a read folder becomes an `external_directory` allow,
- a write folder becomes an `external_directory` allow and an `edit` allow
  (the shared config leaves `edit` at `ask`),
- a web domain becomes a `webfetch` allow,
- all of them add an `instructions` entry pointing at the host-side snapshot of
  the resolved policy, exposed to the sandbox read-only, so the agent can see
  what it may access — and cannot tamper with it.

You do not normally write it by hand. If you prefer comments or full manual
control, create `<project>/opencode.jsonc` instead: OpenCode prefers it over
`opencode.json`, and then ocdash leaves that project's OpenCode config alone.
You then also lose the automatic `instructions` pointer to the policy snapshot,
so ocdash warns — in the dashboard's project row and from the launchers — and
the agent is not told what the sandbox allows until you add the entry by hand.
The sandbox itself is unaffected either way.

### How the two files combine

Verified on OpenCode 2.3.0:

- A project's `permissions` are **merged with** the shared config's, not
  substituted for them: the shared rules stay in force.
- A project rule **wins** for the path or URL it names. In particular it
  overrides the shared `external_directory: * deny` (and the shared
  `edit`/`webfetch` `ask`), so the exception belongs in the *project* file, not
  the global one.

**This is behaviour, not a documented guarantee**: treat it as something to
re-verify after an OpenCode upgrade. The Config dialog's **Show resolved rules**
button shows the resolved Fence config *and* the project's `opencode.json` for
exactly that reason.

### Applying a change

The Fence half is read when the sandbox starts, so **Stop**, then **Open** the
project. The OpenCode half can be reloaded in place instead, without a restart:
`opencode reload` (or `opencode reload --server <url>` for a running server).
Because a folder or domain grant touches both halves, the restart is still the
simple rule of thumb. See <https://opencode.ai/docs/permissions/> for the rules.

## Migration from the old project-local file

Before this design, a project's extra access lived in `<project>/fence.json`
(written by the dashboard) or a hand-written `<project>/fence.jsonc`. The first
time ocdash opens such a project it **imports** those entries into the host
`policy.jsonc` (preferring `fence.jsonc`) and records the source file in
`project.json` as `migrated_from`; the old file is left in place but is no longer
read by ocdash. The dashboard's Config dialog shows a note when this happened;
the note disappears once you remove the old file from the project.

## Personal paths

`policy.jsonc` holds personal paths and is host-side, so it is never committed.
If you keep any per-project files in the project directory (an `opencode.jsonc`,
the optional `.ocdash/shared-domains.jsonc`), add the ones you do not mean to
share to the project's `.gitignore`.
