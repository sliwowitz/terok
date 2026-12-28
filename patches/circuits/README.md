# Circuit support for terok-shield and terok-sandbox

Project circuits (`docs/circuits.md`) need both of these changes.  Without
them `terok circuit up` stops with a message; other projects are not affected.

| Patch | Applies to | What it adds |
|-------|------------|--------------|
| `terok-shield.patch` | `terok-ai/terok-shield` at `66250ad` | a container on a shared bridge, and who may connect to it |
| `terok-sandbox.patch` | `terok-ai/terok-sandbox` at `v0.7.2a3` | the settings for it, and published ports |

Apply each with `git apply`, tests included.  To try them, install both
patched folders into terok's environment and run setup again, because it
records which packages it was run with:

```bash
uv pip install --no-deps -e ../terok-shield -e ../terok-sandbox
.venv/bin/terok setup
```

Release order: shield, then sandbox with a shield range that includes it, then
executor, then the pins in terok.  Terok detects the new sandbox settings by
itself.  Delete this folder afterwards.
