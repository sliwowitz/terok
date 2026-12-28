# Circuit support for terok-shield and terok-sandbox

Project circuits (`docs/circuits.md`) need both of these changes.  Without
them `terok circuit up` stops with a message; other projects are not affected.

| Patch | Applies to | What it adds |
|-------|------------|--------------|
| `terok-shield.patch` | `terok-ai/terok-shield` at `66250ad` | a container on a shared bridge, and who may connect to it |
| `terok-sandbox.patch` | `terok-ai/terok-sandbox` at `v0.7.2a3` | the settings for it, and published ports |

Apply each with `git apply`, tests included.  To try them, run this in terok's
folder with the two patched clones beside it.  The fixed version numbers keep
an existing installation from calling its own setup a downgrade afterwards.

```bash
SETUPTOOLS_SCM_PRETEND_VERSION=0.10.1a1 uv pip install --no-deps -e ../terok-shield
SETUPTOOLS_SCM_PRETEND_VERSION=0.7.2a3 uv pip install --no-deps -e ../terok-sandbox
.venv/bin/terok-shield setup
.venv/bin/pytest tests/integration/test_circuit_podman.py -rs
```

The setup points the shield's hooks, of which a user has one set, at this
folder.  Run your usual `terok setup` when you are done.

Release order: shield, then sandbox with a shield range that includes it, then
executor, then the pins in terok.  Terok detects the new sandbox settings by
itself.  Delete this folder afterwards.
