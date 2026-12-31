# Introduction

This page is for someone who has used AI chat in a browser (ChatGPT, Claude,
Mistral, …) and is curious about letting an AI agent work directly on files on
their own computer — but is wary of the security and privacy implications.

## The problem

Browser chat is effortless: nothing to install, nothing to configure. But every
message, and any file you paste, goes to the provider's servers. For private or
confidential material that is often a non-starter.

A local agent is far more capable: it can read and edit your files, run commands
and see the results. That power is exactly what makes it risky. Most of us would
not hand a friend unrestricted access to our whole home directory, and the same
reasoning applies to an AI agent whose behaviour you do not fully control.

So the goal is to get the convenience of a local agent — without handing it the
keys to your whole computer, and without shipping your data somewhere you do
not trust.

## The approach

Run the agent inside an operating-system sandbox, **one sandbox per project**,
and keep the agent's data local:

- the agent can work on *this* project and nothing else;
- each project's history and settings are kept separately;
- only the requests you choose to make go to your model provider.

That is what ocdash sets up for you.

## The pieces

You do not need to understand all of these to use ocdash, but it helps to know
what each one does.

**OpenCode** — the AI coding agent. Open and source-available, usable from a
terminal, a browser or a desktop app. ocdash runs its **CLI** inside Fence — the
desktop app is a GUI and cannot run in the sandbox — and lets you use either the
CLI's browser interface (`opencode serve`) or its terminal interface (the TUI,
via `octui.py`).
→ <https://opencode.ai>

**bubblewrap (`bwrap`)** — a low-level Linux tool that builds a sandbox out of
kernel "namespaces" and bind mounts: a process inside it sees only the files and
network it is given. It is the same technology Flatpak uses.
→ <https://github.com/containers/bubblewrap>

**Fence** — a policy layer over bubblewrap. Instead of assembling `bwrap`
arguments by hand, you write a small JSON file that says which folders may be
read or written, which network domains are reachable, and which commands are
forbidden. Fence is the part that keeps the agent contained.
→ <https://github.com/fencesandbox/fence> · <https://fencesandbox.com/docs>

**A model provider** — the service that actually runs the AI model. Any
OpenAI-compatible endpoint works. This project's examples use **Melious**, which
offers European-hosted inference; the choice is yours.
→ <https://melious.ai>

**ocdash** — the small piece that ties it together. It starts one sandboxed
OpenCode server per project, keeps each project's data in its own folder, opens
the browser already logged in, and gives you a dashboard to manage it all. For a
single project you can use the terminal interface instead, in the same sandbox.

## How the pieces fit

```
  your browser ──▶ ocdash dashboard (127.0.0.1)
  your terminal ─▶ octui.py (one project)
                       │  starts / stops / opens
                       ▼
                bwrap ──▶ Fence ──▶ opencode serve         (browser)
             (namespaces) (policy)  opencode --standalone  (terminal)
                                       │
                                       ├── your project files (only)
                                       └──▶ your model provider (only the
                                            domains you allowed)
```

## Before you start

You need Linux, `bwrap`, `socat`, Fence, OpenCode and Python 3. The
[README](../README.md) has the requirements and a quick start.

One honest caveat: an OS sandbox is defense in depth, not magic. It reliably
keeps one project away from another and keeps the agent out of your home
directory, but it is not a guarantee against every possible escape, and the
agent can still read its own provider key. Read
[design-notes.md](design-notes.md) for what it does and does not protect.
