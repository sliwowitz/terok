# Container Layers

> [!WARNING]
> This documentation was written by an AI agent and might be inaccurate.

## Overview

terok builds project containers in three logical layers. L0 (dev) and L1 (agent) are project-agnostic and cache well; L2 is project-specific. L0 and L1 are rendered and owned by terok-executor; terok renders the L2 layer (`l2.project.Dockerfile.template`) and drives the builds.

## Layers

### L0 — Development Base (`terok-l0:<base-tag>`)

- Based on `fedora:44` by default (override via `image.base_image`).
- Installs common tooling (git, openssh-client, ripgrep, vim, etc.).
- Creates `/workspace` and sets `WORKDIR` to `/workspace`.
- Verifies or creates the [guest account](usage.md#image-account-and-kit-composition) with passwordless sudo and records its identity in image labels.
- Stages `init-ssh-and-repo.sh` at `/usr/local/bin` and makes it the default `CMD`.
- Default repository root: `REPO_ROOT=/workspace`.

#### Base image families

Officially tested base images: `ubuntu:24.04`, `fedora:44`, `quay.io/podman/stable`, `nvcr.io/nvidia/nvhpc`. The package-manager branch (`apt`/`dnf`) is auto-detected from the image name. For images outside the allowlist, set `image.family: deb` or `image.family: rpm` explicitly:

```yaml
image:
  base_image: rockylinux:9
  family: rpm
```

### L1 — Agent Image (`terok-l1-cli:<base-tag>[-<agents>]`)

Built `FROM` L0. L1 also installs the current workspace initialization
script so rebuilding the agent layer upgrades a cached base safely.

- Installs the agent CLIs and supporting tools selected from the roster (`terok agents list` shows what is available; defaults come from `image.agents`).
- Composes the selected Kit definitions: published mixin images, local scratch-overlay recipes and native integration metadata. Shared published dependencies are deduplicated. Guest identity and local definition inputs distinguish cached image variants; there is no separate `image.kit` selector.
- The unsuffixed tag (`terok-l1-cli:<base-tag>`) is a **default alias**: it points at whichever L1 was last built with the user's configured default agent selection, so host-wide flows (`terok auth <provider>`) can rely on it containing every configured agent. Explicit selections get only their suffixed tag.

#### Vibe installation and upgrades

The local Vibe Kit installs `mistral-vibe==3.2.10` with uv and Python 3.14.
This version supports the native broker integration; the stock upstream
Vibe mixin is not used for this selection. Use
`terok project build <project> --refresh-agents` and recreate the task after
updating that definition. Rebuilding does not replace software in retained
containers. A container-local upgrade affects only that container and is not
a reproducible change to the selected Kit.

Vibe's native experimental model catalog is enabled in the image for CLI,
headless, and ACP sessions. The Mistral backend fetches the catalog through
the vault; fetch failures fall back to local model definitions. Set
`VIBE_EXPERIMENTAL_ENABLE_MODEL_CATALOG=false` to disable it. The old
`vibe-model-sync` helper is no longer used. Rebuild with `--refresh-agents`
and create a new task to adopt the image default and updated launcher.

When defining a model manually, specify both `max_context_length` (total
context window) and `max_output_tokens` (per-response cap). A large context
window does not imply an equally large allowed completion.

Vibe transcripts retain their native location (`~/.vibe/logs/session` by
default) in the configured Vibe mount. Native tool/turn hooks capture only
the current task's root-session ID in `$HOME/.terok/vibe-session-id.txt`;
automatic resume never selects the newest shared transcript. Without a
captured ID the wrapper warns; `vibe --resume` remains available for manual
selection. Old unverified pointers are ignored, not imported. Rebuild and
recreate the task container to install the hook helper and ACP adapter.
Initial instructions and agent-history tracking are unchanged.

Profile backing is independent of vault login scope. Use
[`profiles.scope`](shared-dirs.md#shared-agent-configuration-directories)
`global`, `project` or `task`; when omitted, the previous `credentials.scope`
behavior supplies the default (`shared` selects global profiles, other values
select project profiles). Exposed file-based logins follow profile backing.
Sealed isolation copies the chosen profiles without write-back; task scope
instead selects separate persistent backing for each task. Shared skills have
their own scope and access policy.

### L2 — Project Image (`<project>:l2-cli`)

Built `FROM` the L1 image.

- Applies the project snippet and verifies the guest account. Git setup is selected at launch, not baked into L2.
- Optional dev image (`<project>:l2-dev`) built `FROM` L0 when `--dev` is used.

## Build Flow

`terok project generate <project>` renders Dockerfiles into the per-project build directory:
`L0.Dockerfile`, `L1.cli.Dockerfile`, `L2.Dockerfile`.
The generated L0/L1 files are offline previews. Use `terok project build` to
resolve published content, build local overlays and stage the full context;
generation alone neither fetches registry metadata nor creates a complete Kit
build context.

| Command | Layers Built | When to Use |
|---------|-------------|-------------|
| `terok project build <project>` | Missing L0/L1 variants + L2 | Project config changes |
| `terok project build <project> --refresh-agents` | L1 + L2 | Bust the agent-install cache |
| `terok project build <project> --full-rebuild` | L0 + L1 + L2 (no cache) | Refresh base image + system packages |
| `terok project build <project> --agents <list>\|all` | L1 (if missing) + L2 | One-shot override of which agents bake into L1 |
| `terok project build <project> --dev` | + L2-dev image | Manual debugging container |

`--refresh-agents` resolves the selected Kit definitions again and rebuilds L1,
including local overlay recipes, while reusing the cached development base.
Digest-pinned sources stay at their pinned content; refreshing does not change
a version pin.

`--full-rebuild` passes `--no-cache --pull=always`, forcing a fresh base-image pull and re-running system-package installs.

`--agents <list>\|all` selects which roster entries get baked into L1 for this build only. Defaults come from `image.agents` in `project.yml` (or the global `config.yml`). Different selections produce different L1 tag suffixes (`…-claude-codex`, `…-gh-glab`) and coexist in the local image store.

`<base-tag>` is derived from `image.base_image` (sanitized), e.g. `ubuntu:24.04` becomes `ubuntu-24.04`. Tags are capped at 120 characters (headroom under the OCI 128 limit); when a selection suffix would exceed the cap, the agent portion is replaced with a digest of the sorted selection.

## Runtime Behavior

- `terok task run <project>` (default `--mode cli`) creates a fresh task and
  runs a container from `<project>:l2-cli`.  `--mode toad` uses the same
  L2 image with the Toad browser TUI entry point.
- Prepares a managed workspace and agent profiles, or uses an explicit live host workspace at `/workspace`.
- Managed project Git setup runs only with Gate enabled and no operator workspace.

See [Shared Directories](shared-dirs.md) for mount details.

## GPU Support

GPU passthrough is opt-in per project (`run.gpus` in `project.yml`). The value selects vendors — `all` (auto-detect), `nvidia`, `amd`, `intel`, or a list — and terok adds the matching Podman flags (CDI when available, the vendor's documented device nodes otherwise). See [GPU Passthrough](usage.md#gpu-passthrough) for details.
