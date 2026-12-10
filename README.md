# herdr-servers

A [Herdr](https://herdr.dev) plugin that answers three questions about the dev servers your
agents leave running:

1. **What is listening, and where did it come from?** Each listening TCP port, with the
   space › tab › pane that owns it.
2. **What is orphaned?** Servers whose pane or space is gone (closed pane, `setsid`/`nohup`,
   background agent, moved pane).
3. **What can I safely kill?** Kill a server, or stop its Docker container, with a y/N
   confirmation. pid 1, the herdr server, pane shells and system binaries are refused.

Single Python file, standard library only. Needs Python 3.9+, `lsof`, `ps` and Herdr 0.9.0+.
Works on macOS and Linux.

![Servers popup: listening ports by space and tab, with filter tabs and key hints](docs/servers-popup.png)

## Install

```bash
herdr plugin install gtalarico/herdr-servers
```

Pin a release with `--ref v0.2.0`; `herdr plugin update` keeps that ref. To work on the
plugin from a local checkout instead, run `herdr plugin link /path/to/herdr-servers`.

The sidebar watcher starts with the Herdr server and restarts itself whenever you focus a
space or tab or create a pane.

## Show ports in the sidebar

A plugin can't add a sidebar section; it publishes tokens that you place in rows. Add this to
your Herdr config:

```toml
[ui.sidebar.spaces]
rows = [["state_icon", "workspace"], ["branch", "git_status"],
        [{ token = "$ports", fg = "#89b4fa" }, { token = "$orphans", fg = "#f9e2af" }]]

[ui.sidebar.agents]
rows = [["state_icon", "machine", "workspace", "tab"], ["agent", { token = "$ports", fg = "#89b4fa" }]]
```

- `$ports` on a space: the ports of its live servers, e.g. `:3000 :5173`.
- `$orphans` on a space: `⚠ N orphan` when servers started there have lost their pane.
- `$ports` on an agent row: that pane's ports.

## Views

| Action | What it opens |
| --- | --- |
| `open` | **Servers** panel (split): herdr servers grouped by space, orphans, and optionally everything else (`a`) |
| `popup` | The same panel as a popup |
| `machine` | **Ports** view (popup): every listening port on the machine, ranked by usefulness, with filters (`useful`, `herdr`, `orphans`, `all`), search (`/`), open in browser (`o`), copy URL (`c`) |

In the **Servers** panel, `←`/`→` (or `1`-`4`, `h`/`l`, Tab) switch between the same filter
tabs as the Ports view: `useful` (dev-looking servers: herdr, orphans, dev, docker, services), `herdr`
(the default), `orphans` and `all`. `d` cycles the PROCESS column (`name` hides it, `short` trims
paths to `node …/vite --port 5173`, `full` shows the whole command) and `D` expands the
selected row with its full command, full path, ancestry chain, origin and pane.

Both views: `⏎` focuses the server's pane, `t` opens a process tree, `x`/`X` sends
SIGTERM/SIGKILL. In the tree, `K` terminates a whole subtree.

## CLI

```bash
python3 herdr_servers.py list --all
```

| Command | |
| --- | --- |
| `list [--json] [--all]` | Print servers (default command) |
| `ui [--machine]` | Panel, or the ports view |
| `kill <port\|pid> [-9]` | Kill whatever owns a port, or a pid |
| `config [--init]` | Show the effective config and any errors, or write a starter `config.toml` |
| `watch [--daemon]`, `ensure`, `stop` | Sidebar watcher control |
| `open [--placement ...] [--entrypoint panel\|machine]` | Open or focus a view |

`HERDR_SERVERS_INTERVAL` sets the watcher's scan interval in seconds (default 4). State lives
in `$HERDR_PLUGIN_STATE_DIR` (`last.json`, `watch.err`, `watch.lock`).

## Configuration

The `useful` filter is configurable. The file is `config.toml` in the plugin's config
directory (`herdr plugin config-dir herdr-servers`, normally
`~/.config/herdr/plugins/config/herdr-servers/`). Write a commented starter with
`python3 herdr_servers.py config --init`. Changes apply on the next scan.

```toml
[useful]
# Origins the `useful` filter shows. All origins:
#   herdr orphan dev docker service agent app system
origins = ["herdr", "orphan", "dev", "docker", "service"]

# Strings are process names (the NAME column, case-insensitive); numbers are ports.
always = ["ollama", "ngrok", 11434]
never = ["Spotify", 7000]   # never wins over always
```

Every listener gets one origin, from the first rule that matches:

| Origin | Rule |
| --- | --- |
| `docker` | Docker Desktop, OrbStack, colima, podman… port forwarder |
| `agent` | an AI agent's own port (claude, codex, gemini, …) |
| `herdr` | runs in a live herdr pane |
| `orphan` | its herdr pane or space is gone |
| `system` | macOS system binary (`/System/`, `/usr/libexec/`, known daemons) |
| `app` | editor/IDE helper (VS Code, Cursor, JetBrains, Zed, Xcode) |
| `dev` | descends from a shell outside herdr, or a runtime (node, bun, python…) run from a project dir |
| `app` | binary inside an app bundle, `/Applications` or `/Library` |
| `service` | database or web daemon, Homebrew binary, anything else |

`D` in the Servers panel shows why a server is or isn't useful. Config errors show in the
header and in `herdr_servers.py config`; the valid parts of the file still apply.

The config needs no `tomllib`: on Python < 3.11 a built-in reader handles its subset of TOML.

## How attribution works

Every process started in a pane inherits `HERDR_PANE_ID`, and keeps it after it is re-parented
to launchd/init. A server is **live** when its ancestry reaches a pane shell, or its
`HERDR_PANE_ID` names a pane that still exists. It is an **orphan** when that pane is gone, or
it descends from the herdr server with no pane. Everything else is external.

Testing orphans: closing a pane kills its process group, so a plain `&` job is not a valid
test. Use `setsid`:

```bash
setsid python3 -m http.server 8999 &
```

then close the pane.

## Limitations

- Docker ports belong to the Docker forwarder, not to the pane that ran `docker compose`.
  The forwarder (Docker Desktop, OrbStack, colima…) is never attributed to a pane, even
  when it was started from one: it serves every container on the machine. It shows under
  the `useful` filter as `(docker)`.
- A moved pane gets a new ID; servers already running in it keep the old one and show as
  orphans.
- Only your own processes' environments are readable.
- A scan takes about 2s, nearly all of it `lsof`.

## License

MIT. See [LICENSE](LICENSE).
