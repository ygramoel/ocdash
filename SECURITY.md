# Security policy

## Reporting a vulnerability

Please report security issues **privately**. Do not open a public issue.

Preferred: GitHub's **private vulnerability reporting** — open the repository's
**Security** tab and click **Report a vulnerability**.

You can also email johan.cockx@sikando.com

Please include, if you can: a description, steps to reproduce, the affected
version, and any suggested fix or mitigation.

## Scope

This project is about keeping an AI agent contained. Reports that are especially
relevant:

- a way for a sandboxed agent to read or write outside its project, or to reach
  another project's server or data;
- a way to reach the dashboard from outside the machine, or to bypass its token,
  `Host` check or `roots` restriction;
- a command-policy or network-allowlist bypass in the generated configuration;
- leaking the per-run server password or the provider API key beyond the paths
  the documentation already describes.

## Known limitations (not vulnerabilities)

Some behaviour is documented and accepted rather than a bug — see
[`docs/design-notes.md`](docs/design-notes.md):

- A sandboxed agent can read its own `OPENCODE_PASSWORD` and the provider API
  key, because it inherits the server's environment.
- A sandboxed agent can read and modify its own project's OpenCode database.
- The dashboard runs outside the sandbox, and the agent can reach the loopback
  server it was started for (but not other projects').

Fence is a separate project. Fence-level surprises (for example, in how it mounts
paths) belong in the [Fence issue tracker](https://github.com/fencesandbox/fence).

## Supported versions

Only the latest release is supported.
