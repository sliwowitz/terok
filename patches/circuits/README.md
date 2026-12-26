# Circuit support for terok-shield and terok-sandbox

Project circuits (`docs/circuits.md`) need one new setting in each of these
packages.  Until both are released, `terok circuit` runs a circuit's services,
and a task of such a project is refused with a message.

| Patch | Applies to |
|-------|------------|
| `terok-shield.patch` | `terok-ai/terok-shield` at `66250ad` |
| `terok-sandbox.patch` | `terok-ai/terok-sandbox` at `v0.7.2a3` |

Apply each with `git apply`, tests included.  Order: release shield, then
sandbox with a shield range that includes it, then executor, then update the
pins in terok.  Terok detects the new sandbox setting by itself.  Delete this
folder afterwards.
