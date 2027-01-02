# Shared Directories

> [!WARNING]
> This documentation was written by an AI agent and might be inaccurate.

## Overview

Tasks can mount host directories for the workspace, project files, and shared agent configuration.

## Per-Task Workspace

- Host path: `<sandbox_live_dir>/tasks/<project_name>/<task_id>/workspace-dangerous` (default `~/.local/share/terok/sandbox-live/tasks/...`)
- Mounted as: `<host_dir>:/workspace:Z`
- Created automatically when the task runs (permissions `700`).
- The project repository is cloned or synced here by `init-ssh-and-repo.sh`.

> **Security warning:** The container has full write access to this directory and
> could have rewritten git hooks, checked in malicious scripts, or otherwise
> poisoned the repository. **Do not execute code or run `git` commands in this
> directory from the host.** The safer way to interact with agent work is through
> the **git gate** — a host-controlled bare repo where agents push their
> changes for human review before promotion to upstream.

## Operator-owned workspace and additional binds

```bash
terok task run myproj --workspace "$PWD" \
  --volume "$HOME/reference:/reference:ro" \
  --volume "$HOME/build-cache:/workspace/build:rw"
```

The workspace is an **existing** host directory, used as-is at `/workspace`.
Project Git settings do not authorize cloning into it or changing its remotes.
The task keeps its own metadata and configuration tree separately; deleting the
task never deletes these operator-selected sources.

Trusted project defaults use the same syntax:

```yaml
run:
  workspace: ~/checkouts/myproj
  volumes:
    - ~/reference:/reference:ro
    - ./cache:/workspace/build:rw
```

Relative project sources resolve from the project directory; CLI sources
resolve from the calling directory. `--workspace` replaces the project default;
CLI `--volume` options append to `run.volumes`. A project-wide workspace shares
**one checkout** across tasks. Omit it for independent managed workspaces.

Paths are resolved and saved at task creation. Restart/recreation keeps that
selection even if project defaults change; a missing source is an error, not
permission to create an empty replacement. Additional binds support files and
directories. Duplicate guest destinations (including a second `/workspace`) and
mounts hiding managed runtime or agent channels are rejected. Nested mounts are
supported and mounted parent-first.

**Explicit binds remain live even for sealed tasks**, and each is reported with
its read-only/read-write access. Other sealed storage remains copied. There is
no automatic SELinux relabel: append `z` or `Z` only when intended, because a
relabel changes host metadata even on a read-only bind. Example:
`~/reference:/reference:ro,z`.

Managed Git initialization requires an enabled Gate and an assigned repository.
With Gate disabled, project repository setup is skipped with a warning; there
is no direct-clone fallback. An enabled Gate without its required mirror fails
with a `terok project gate-sync` hint. Arbitrary additional binds are never
scanned or initialized as repositories.

## Project share

The CLI and TUI new-project wizards enable **Share a writable folder across
this project's tasks** by default. Accepting writes `shared_dir: true` at
the top level of `project.yml`. Declining leaves it out. Existing projects
are unchanged: an absent key or `false` disables the share.

With `true`, the share is `_shared/` under the project's tasks root.
You can also set `shared_dir` to an absolute host directory. Project
initialization creates the directory if needed, so you can put files
there before starting the first task. Run `terok project list` to see the
host path as `shared=…`. If you skip initialization, task launch still
creates a missing directory. Sealed projects neither create nor mount the share.

When mounted, the share is available as `$TEROK_SHARED_DIR` (`/shared`).
The bundled instructions ask agents to save standalone deliverables under
`$TEROK_SHARED_DIR/$TASK_ID/` and report verified paths. For example,
`/shared/v9krt/report.pdf` is available on the host as
`<tasks_root>/_shared/v9krt/report.pdf` with the wizard default.

**Task subdirectories keep files organized, not private.** Other tasks
in the project can read, change, or delete them. Keep secrets out of the
share and treat files there as untrusted.

## Inspecting effective defaults

`terok config resolved <project>` and the TUI project detail panel show the
vault login scope, profile and skills scopes, storage isolation and
explicit live bindings. These are **new-task defaults**, not a claim about a
retained container: its saved workspace and bind grants can differ.

Vault scope and profile scope are independent. If `profiles.scope` is omitted,
`credentials.scope: shared` retains host-wide profiles; `shared-login` and
`project` retain project profiles. An explicit `profiles.scope` selects global,
project or task backing without moving vault credentials.

With shared isolation, profile mounts are live read/write at the chosen scope.
With `sealed`, each container gets a writable snapshot at creation, not a blank
profile. Container changes survive stop/start, but recreation takes a fresh copy
of backing; there is no profile write-back. Explicit operator binds are listed
separately because they stay live even when sealed. Exposed OAuth opt-ins are
also separate: those file-based logins follow profile folders, not vault scope.

Kit-requested storage is determined by the built image. It also follows terok
isolation; sealed copies do not promise the Kit's sharing or persistence across
recreation. This summary does not resolve a Kit or read credentials.

## Shared Agent Configuration Directories

Profiles contain agent preferences and client-managed state. They are mounted
into shared tasks or copied into sealed tasks, and created on first use.
Configure their backing independently of credentials:

```yaml
profiles:
  scope: project               # global | project | task
skills:
  scope: all                   # all | global | project | task
  access: readonly             # off | readonly | readwrite
```

| `profiles.scope` | Profile backing | Who shares it in shared isolation? |
|---|---|---|
| `global` | `<global mounts>` (`<sandbox_live_dir>/mounts` by default) | Tasks selecting the global scope |
| `project` | `<project dir>/mounts` | Tasks in this project |
| `task` | `<task dir>/profiles` | This task only |

When `profiles.scope` is omitted, existing `credentials.scope` values keep
their previous profile locations:

| `credentials.scope` | Default profile scope | Vault logins |
|---|---|---|
| `shared` (default) | `global` | Host-wide |
| `shared-login` | `project` | Host-wide |
| `project` | `project` | This project |

An explicit profile scope does not alter the vault column. There is still no
`credentials.scope: task`; task-local profiles are not task-local vault accounts.
Scopes choose directories, not automatic inheritance: selecting project or task
profiles does not copy preferences from global profiles. Sealed mode separately
copies the selected backing without write-back.

Ordinary profile changes are visible to other tasks sharing that backing.
Brokered credential files, task-specific routes and daemon controls remain
private adaptations, not a reason to stop sharing all preferences or history.
The runtime does not classify every file an agent may create as settings,
memory or session data.

`image.agents` selects software, not access to data. A task may still mount
unversioned profile folders for tools not installed in its image. Use
`profiles.scope: task` to avoid mounting other tasks' profiles. Vault access
is a separate choice and applies to the whole task.

Changing scope does not move or delete existing data. Recreate CLI and Toad
containers (`terok task restart <project> <task> --recreate`) and start new
headless tasks to use the new backing. Copy only the state you intend to share.
`terok agents dir claude --project <name>` shows the project-selected profile
location when it is not task-specific; the task directory identifies task
backing. For separate vault credentials, choose `credentials.scope: project`
and authenticate with `terok auth <provider> --project <name>`.

An exposed login (`agent.<name>.expose_oauth_token`, for Claude and Codex) is a
file in the agent directories, not in the vault.  The agent reads and renews it
there, and the firewall allows the provider's hosts for it.  The agent starts
in a task whose directories hold no login yet, and asks for one itself.

- With global profiles, participating tasks use the host-wide directory and its exposed login.
- A project with its own directories needs its own exposed OAuth login:
  `terok auth <name> --project <project>`. It can still use a vaulted API key
  instead. With `project`, a launch stops if there are no logins at all.
- In a private task profile, host or project file logins are not copied.
  Host authentication for that project writes only to the vault. To use
  exposed OAuth, sign in inside the task instead. Project-level profile
  imports and `terok agents dir --project` need a shared backing directory
  and refuse this scope rather than falling back to the global store.
  A sealed task has no write-back to its host profile.

`terok vault clean` leaves intentionally exposed logins in place. To clean
accidental leaks in private folders, use
`terok vault clean --mounts "$(terok agents dir --project myproj)"`.

> **Trust boundary:** Mount directories are intentionally separated from the
> vault credential store (`~/.local/share/terok/vault/`) since containers have
> read-write access to mounts and could potentially poison them.

The examples below use the default guest home `/home/agent`; substitute a
compatible selected guest's home. The [Codex Kit](usage.md#image-account-and-kit-composition)
uses `_codex-config` to back `CODEX_HOME=/var/lib/terok/codex`. Mounting
over `~/.codex` would hide the installed CLI. Preferences and history use the
usual profile scope, but daemon directories, package cache, brokered login
snapshot and endpoint configuration are private to each task.

| Host Dir | Container Mount | Purpose |
|----------|----------------|---------|
| `_codex-config` | `/var/lib/terok/codex` | Codex preferences and history |
| `_claude-config` | `/home/agent/.claude` | Claude Code credentials (`CLAUDE_CONFIG_DIR` is set) |
| `_vibe-config` | `/home/agent/.vibe` | Mistral Vibe credentials |
| `_blablador-config` | `/home/agent/.blablador` | Blablador credentials (OpenCode 2 provider config is task-local) |
| `_opencode-config.g1` | `/home/agent/.config/opencode` | OpenCode 2 config (use `terok config import-opencode`) |
| `_opencode-data.g1` | `/home/agent/.local/share/opencode` | OpenCode 2 data, including history (shared by Blablador and plain OpenCode) |
| `_opencode-state.g1` | `/home/agent/.local/state` | OpenCode 2 state (shared by both) |
| `_gh-config` | `/home/agent/.config/gh` | GitHub CLI config |
| `_glab-config` | `/home/agent/.config/glab-cli` | GitLab CLI config |
| `_pi-config` | `/home/agent/.pi` | Pi credentials |
| `_toad-config` | `/home/agent/.config/toad` | Toad config |
| `_coderabbit-config` | `/home/agent/.coderabbit` | CodeRabbit credentials |
| `_sonar-config` | `/home/agent/.sonar` | Sonar credentials |
| `_kisski-config` | `/home/agent/.kisski` | KISSKI (OpenCode provider) config |
| `_openrouter-config` | `/home/agent/.openrouter` | OpenRouter (OpenCode provider) config |

The table follows terok-executor's native profile contributions. A content-only
Kit does not automatically receive a profile mount. Managed shared profiles use
`:z` (shared SELinux label); the managed workspace uses `:Z` (private label).

> **Note:** SSH keys are **not** mounted into containers.  The vault's
> SSH signer answers signing requests over the per-container socket (TCP
> in `services.mode: tcp`) — private keys never enter the container.
> See `terok project ssh-init` for key generation.

### Shared skills

`skills.scope` defaults to `all`, combining the available stores below. Select
`global`, `project` or `task` to expose only that store. This is additive
composition, not an override chain: duplicate skill names across stores or a
collision with a selected bundled skill fail instead of silently choosing one.

| Store | Host directory |
|---|---|
| Global | `<global mounts>/skills` |
| Project | `<project mounts>/skills` |
| Task | `<task dir>/skills` |

`skills.access` defaults to `readonly`. `readwrite` allows writes only when the
Kit also requests them; `off` disables host-store exposure. Missing or empty
stores are not errors. Each declared agent discovery directory receives the
selected skills. Image-bundled skills remain available independently of host
sharing. Skills are agent input, not trusted host instructions. Store roots and
entries must not be symlinks.

A sessions Kit is a separate add-on, not synonymous with a skills or profile
scope. Some upstream session hooks link broad data directories, including
skills or authentication-shaped files. The current native integration refuses
sessions Kits with shared profiles; use task-scoped profiles for compatible
combinations. The stock Codex sessions Kit is refused with the managed Codex
runtime home rather than silently persisting the wrong directory.

### Storage generations

An image records the shared mount layout for each installed agent. The
generation identifies a set of directories, not an agent version. Generation
zero uses the original host names, including for images without a storage
label. Later generations append `.gN` under the selected global, project or
task profile root. Paths inside the container stay the same.

OpenCode is the first agent to use this layout. A refreshed image uses the
`.g1` directories above. Older images still use `_opencode-config`,
`_opencode-data` and `_opencode-state`. Terok does not copy or delete files
between generations. Keep older directories until no task or image needs
them and you have backed up any data you want to retain.

## SSH Key Management

SSH keys are generated and stored on the **host only** — they are served to
containers via the vault's SSH signer (Unix socket or TCP per
`services.mode`, phantom-token authenticated).  Public HTTPS repos don't
need SSH setup at all.

### Setup

```bash
terok project ssh-init <project_name> [--key-type ed25519|rsa] [--comment STRING] [--force]
```

Mints a keypair directly into the vault credential database; no on-disk
key files are created.  The public key is printed for registration as a
deploy key on the Git host.

## Vault

The vault holds real API keys and OAuth tokens on the host
and injects **phantom tokens** into containers.  When a container makes
an API call, the proxy intercepts the phantom token and swaps it for the
real credential — the actual secret never enters any container.

### Per-task tokens

| Auth method | Token scope | Notes |
|-------------|------------|-------|
| API key (all providers) | Per-task | Each task gets a unique phantom token.  Tokens are not auto-revoked at task end — use `terok task revoke-credentials`. |
| OAuth (Claude, Codex, etc.) | Per-task | Same per-task lifecycle as API keys.  Claude and Codex read the token from their login file: each task mounts its own read-only copy. |
| Exposed OAuth (Claude, Codex) | None | The task holds the real login; the vault takes no part.  See [above](#shared-agent-configuration-directories). |

Claude Code determines the subscription plan display ("Claude Max",
"Claude Pro", etc.) by reading `~/.claude/.credentials.json`.  If the token
comes from the `CLAUDE_CODE_OAUTH_TOKEN` environment variable instead, it always
shows "Claude API" regardless of subscription metadata.  So the phantom token
goes into the file.

The file in the agent directory itself holds a fixed marker in place of the
token.  A task created by an earlier release mounts a copy with this marker.  The
vault takes it on a Unix socket (`services.mode: socket`, the default), not over
TCP: recreate such a task there.

## Git Identity

terok configures git author/committer identities to distinguish AI-generated commits. The mapping is controlled by `git.authorship` in `project.yml` or global `config.yml`:

| Mode | Author | Committer |
|------|--------|-----------|
| `agent-human` (default) | AI agent | Human |
| `human-agent` | Human | AI agent |
| `human` | Human | Human |
| `agent` | AI agent | AI agent |

Each agent wrapper supplies its own AI identity (e.g. `Claude <noreply@anthropic.com>`, `Codex <noreply@openai.com>`, `Mistral Vibe <vibe@mistral.ai>`), allowing multiple agents to coexist in the same container.

Human credentials are resolved in order:
1. Per-project `git.human_name` / `git.human_email` in `project.yml`
2. Global `git.human_name` / `git.human_email` in `config.yml`
3. `git config --global user.name` / `user.email`
4. `Nobody <nobody@localhost>`

Agent email addresses are GitHub-recognized and display with avatars in commit history.

## Quick Reference

```text
/workspace                        ← <sandbox_live_dir>/tasks/<project>/<task>/workspace-dangerous:Z
/var/lib/terok/codex              ← <mounts_dir>/_codex-config:z
/home/agent/.claude               ← <mounts_dir>/_claude-config:z
/home/agent/.vibe                 ← <mounts_dir>/_vibe-config:z
/home/agent/.blablador            ← <mounts_dir>/_blablador-config:z
/home/agent/.config/opencode      ← <mounts_dir>/_opencode-config.g1:z
/home/agent/.local/share/opencode ← <mounts_dir>/_opencode-data.g1:z
/home/agent/.local/state          ← <mounts_dir>/_opencode-state.g1:z
(… one <mounts_dir>/_<name>-config mount per further roster entry)
```

Run `terok config paths` to see resolved paths on your system.
