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

## Install

```bash
herdr plugin link /path/to/herdr-servers
```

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
| `watch [--daemon]`, `ensure`, `stop` | Sidebar watcher control |
| `open [--placement ...] [--entrypoint panel\|machine]` | Open or focus a view |

`HERDR_SERVERS_INTERVAL` sets the watcher's scan interval in seconds (default 4). State lives
in `$HERDR_PLUGIN_STATE_DIR` (`last.json`, `watch.err`, `watch.lock`).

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
- A moved pane gets a new ID; servers already running in it keep the old one and show as
  orphans.
- Only your own processes' environments are readable.
- A scan takes about 2s, nearly all of it `lsof`.
