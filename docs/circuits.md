# Project Circuits

A circuit is a project's own network.  You name service containers — a web
server and its database, say — and terok runs them on it.  Every new task of
the project joins the same network and can use the services by name.

Two questions are answered separately:

- **Inside:** which member may connect to which other member?
- **Leaving:** which service may connect to the outside?

Everything you do not list is refused.  A task's own way out stays with its
[shield](shield-security.md), exactly as without a circuit.

## Requirements

- Rootless Podman 5.6 or newer.  Ubuntu 24.04 ships 4.9, so circuits do not
  run there.  Projects without a circuit are not affected.
- `nft` on the host, and a kernel with `CONFIG_NFT_BRIDGE_META`, which
  distribution kernels have.  Without it `terok circuit up` stops with an
  error before it starts any service.
- `services.mode: socket` and the shield turned on.

## The recipe

In `project.yml`:

```yaml
circuit:
  services:
    db:
      image: docker.io/library/postgres:17
      env: {POSTGRES_PASSWORD: dev}
      volumes: ["data:/var/lib/postgresql/data"]
    web:
      image: docker.io/library/python:3.13
      command: ["python", "-m", "http.server", "8000"]
  inside:
    - "web -> db:5432"
    - "tasks -> web:8000"
    - "tasks -> db:5432"
  leaving:
    - "web -> 203.0.113.7:443"
```

- **Services** start in the order you write them.  Terok waits until a service
  answers on every port that an `inside` rule names before it starts the next.
- **`tasks`** in a rule means every task of the project.  Tasks cannot connect
  to each other unless a rule says so, and a task's shield refuses incoming
  connections in any case.
- **Rules** cover TCP.  `leaving` takes an IPv4 address or range, not a host
  name.  Services have no name server; they find each other by name through
  their hosts file.
- **Volumes** are named volumes that belong to the circuit.  Host folders are
  refused.
- **`env`** is plain text in `project.yml`.  Use test credentials.
- **`subnet`** fixes the circuit's private /24.  Without it terok picks a free
  one.

What the services pretend to be is up to the recipe.  Terok runs them, puts
the tasks beside them and controls the connections.

## Running it

```bash
terok circuit up myproj       # start, or apply an edited recipe
terok circuit status myproj   # members, tasks and rules
terok task run myproj         # new tasks join by themselves
terok circuit down myproj     # stop; volumes stay
```

A task of a project with a circuit does not start while the circuit is down.
`down` in turn refuses while tasks are running.

A task keeps the network and the service names it was created with.  After you
add a circuit or a new service to a project, recreate its older tasks with
`terok task restart myproj <task> --recreate`.

### Changing connections live

```bash
terok circuit open myproj "tasks -> db:5432"
terok circuit cut myproj "web -> db:5432"
terok circuit freeze myproj   # stop all traffic, keep everything running
terok circuit thaw myproj
```

A cut and a freeze also stop connections that are already open.  Live changes
last until `down`; edit the recipe to keep them.  `open` and `cut` change
`inside` rules only.

### Starting over

`terok circuit reset myproj` restarts the services with empty volumes.
Running tasks and the rules stay as they are.  All tasks of a project share
the same services, so a reset affects every one of them.

## Limits

- A task on a circuit cannot publish a port, so web-mode tasks do not start.
- The `krun` runtime is not supported.
- IPv4 and TCP only.

## How it works

Terok creates one Podman bridge network per circuit.  Services get fixed
addresses in the lower half of the subnet, tasks get theirs from the upper
half.  The rules name that upper half once, so a new task needs no change.

The firewall has two parts, because Linux asks in two places.  Traffic between
two members never leaves the bridge and is judged there.  Traffic that leaves
is routed and judged on its way out.  Terok replaces both parts in a single
step, so there is no moment without rules.

With rootless Podman these rules live in Podman's own network namespace, not
in the host's firewall.  Podman removes that namespace when its last container
stops, and the rules with it.  An idle container, the circuit's *keeper*,
keeps it in place.  Terok starts services only after it has seen the rules in
the kernel.  It runs them with `--rm`, so that a stopped service cannot be
started again behind its back.
