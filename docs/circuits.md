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
- `services.mode: socket`, and the shield set up and turned on.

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
  to each other unless a rule says so.
- **Rules** cover TCP.  `leaving` takes one IPv4 address, not a range or a host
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
terok circuit freeze myproj   # refuse every connection between members
terok circuit thaw myproj
```

A cut and a freeze also end connections that are already open.  Live changes
last until `down`; edit the recipe to keep them.  All of them are about
connections inside.  A freeze leaves the ways out, and the web pages of tasks,
as they are; `terok panic` cuts those.

### Web tasks

A web-mode task joins like any other.  Every task has its own address, so all
of them can use the same port inside, and a rule such as `web -> tasks:3000`
lets a service call them there.  Your browser is not on the circuit.  It
reaches a web task through the port on the host that terok picks, as always.

### Without terok

Each service is an ordinary container that carries its own rules, so Podman
alone can stop and start it:

```bash
podman stop terok-circuit-myproj.web
podman start terok-circuit-myproj.web   # comes back with its rules
```

`terok circuit commands myproj` prints the `podman` commands that make the
circuit from nothing: the network, the volumes, the services.  Keep them in a
script, or turn them into systemd units.  They need the shield's hooks and the
files `terok circuit up` wrote, but not terok.  They contain the `env` values.

A container you put on the network yourself, without those shield options, has
no rules of its own.  Members can connect to it.  It can connect to a member
only where a rule lets tasks do so, because it gets a task's address.

### Starting over

`terok circuit reset myproj` restarts the services with empty volumes.
Running tasks and the rules stay as they are.  All tasks of a project share
the same services, so a reset affects every one of them.

## Limits

- The `krun` runtime is not supported.
- IPv4 and TCP only.

## How it works

Terok creates one Podman bridge network per circuit.  Services get fixed
addresses in the lower half of the subnet, tasks get theirs from the upper
half.  A rule about tasks names that upper half once, so a new task needs no
change anywhere.

There is no firewall for the circuit as a whole.  Every member has a
[shield](shield-security.md) in its own network namespace, and the receiving
one decides who may connect.  The shield's OCI hook loads those rules before
the container's first process runs, at every start.  If it cannot, the
container does not start.  Nothing else has to run: when the last member
stops, Podman takes its network namespace down, and the next start brings back
everything.

A live change replaces the list of one member, in the kernel and in the file
the hook loads next time.  Incoming packets are checked against the list one
by one, also those of an open connection, which is why a cut takes effect at
once.
