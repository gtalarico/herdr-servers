"""Unit tests for the pure parts of herdr_servers (parsing, attribution, classification,
tokens, lock). They use fixed sample output and never inspect the live system."""
import contextlib
import io
import os
import signal
import sys
import tempfile
import tomllib
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import herdr_servers as hs  # noqa: E402

HOME = hs.HOME

PS = f"""\
    1     0  10-00:00:00 /sbin/launchd
  100     1     05:00:00 /opt/herdr/bin/herdr server
  200   100     04:00:00 -zsh
  210   200     03:00:00 node /usr/local/bin/claude
  220   210     01:02:03 node {HOME}/proj/node_modules/.bin/vite
  230   200        12:34 python3 -m http.server 8000
  240     1        00:30 python3 -m http.server 8999
  250     1        00:30 python3 -m http.server 8998
  260   100        00:30 ruby puma
  270     1     01:00:00 /Applications/Visual Studio Code.app/Contents/MacOS/Electron
  280     1     01:00:00 /usr/libexec/rapportd
  290     1     01:00:00 /usr/local/bin/redis-server *:6379
  300     1     01:00:00 /Applications/Docker.app/Contents/MacOS/com.docker.backend
  310   210     01:00:00 node /usr/local/bin/claude --ide
  320     1     01:00:00 /Applications/Visual Studio Code.app/Contents/MacOS/Electron --x
  330   340     01:00:00 node server.js
  340     1     01:00:00 /bin/zsh -l
"""

PS_ENV = """\
  220 node vite HERDR_PANE_ID=p1 HERDR_TAB_ID=t1 HERDR_WORKSPACE_ID=w1
  240 python3 -m http.server 8999 HERDR_PANE_ID=p_dead HERDR_TAB_ID=t1 HERDR_WORKSPACE_ID=w1
  250 python3 -m http.server 8998 HERDR_PANE_ID=p_x HERDR_TAB_ID=t9 HERDR_WORKSPACE_ID=w_gone
  320 Electron HERDR_PANE_ID=p_dead2 HERDR_WORKSPACE_ID=w1
"""

LSOF = f"""\
p220
cnode
fcwd
n{HOME}/proj
f20
n127.0.0.1:5173
f21
n[::1]:5173
p230
cPython
fcwd
n{HOME}/proj
f3
n*:8000
p240
cpython3
fcwd
n{HOME}/tmp
f3
n*:8999
p250
cpython3
fcwd
n{HOME}
f3
n0.0.0.0:8998
p260
cruby
fcwd
n{HOME}/app
f5
n127.0.0.1:9292
p280
crapportd
fcwd
n/
f4
n*:49152
p290
credis-server
fcwd
n/
f6
n127.0.0.1:6379
p300
ccom.docke
fcwd
n/
f9
n*:5432
p310
cnode
fcwd
n{HOME}
f30
n127.0.0.1:40000
p320
cElectron
fcwd
n/
f30
n127.0.0.1:41000
p330
cnode
fcwd
n{HOME}/side
f12
n*:4000
f13
n10.0.0.5:4000->10.0.0.9:51000
"""

SNAPSHOT = {"snapshot": {"workspaces": [
    {"id": "w1", "label": "web", "tabs": [
        {"id": "t1", "label": "dev", "panes": [
            {"id": "p1", "label": "", "terminal_title_stripped": "vite", "agent": "claude"},
            {"id": "p2", "label": "server"}]}]},
    {"id": "w2", "name": "api", "tabs": []}]}}

SHELLS = {200: "p1"}
DOCKER_PS = "db\tpostgres:16\t0.0.0.0:5432->5432/tcp, :::5432->5432/tcp\n" \
            "web\tghcr.io/acme/web:1\t0.0.0.0:8080-8082->80-82/tcp\n"


def build(include_external):
    procs = hs.parse_ps(PS)
    hs.parse_ps_env(PS_ENV, procs)
    rows, cwds = hs.parse_lsof(LSOF)
    snap = hs.index_snapshot(SNAPSHOT)
    docker = hs.parse_docker_ps(DOCKER_PS)
    servers = hs.build_servers(rows, cwds, procs, snap, SHELLS, docker, include_external)
    return {s.pid: s for s in servers}, [s.pid for s in servers], snap


class Parsing(unittest.TestCase):
    def test_lsof(self):
        rows, cwds = hs.parse_lsof(LSOF)
        self.assertEqual(cwds[220], f"{HOME}/proj")
        self.assertIn({"pid": 220, "comm": "node", "bind": "::1", "port": 5173}, rows)
        self.assertFalse(any(r["port"] == 51000 or r["bind"].startswith("10.0.0.5:4000-")
                             for r in rows), "connections must be skipped")

    def test_env(self):
        procs = hs.parse_ps(PS)
        hs.parse_ps_env(PS_ENV, procs)
        self.assertEqual(procs[220]["env"], {"pane": "p1", "tab": "t1", "workspace": "w1"})
        self.assertEqual(procs[100]["cmd"], "/opt/herdr/bin/herdr server")

    def test_snapshot_nested_and_flat(self):
        s = hs.index_snapshot(SNAPSHOT)
        self.assertEqual(s.ws_order, ["w1", "w2"])
        self.assertEqual(s.panes["p1"]["label"], "vite")
        self.assertEqual(s.panes["p1"]["workspace_id"], "w1")
        self.assertEqual(s.ws_label("w2"), "api")
        flat = hs.index_snapshot({"workspaces": [{"id": "w"}], "tabs": [
            {"id": "t", "workspace_id": "w"}], "panes": [{"id": "p", "tab_id": "t"}]})
        self.assertEqual(flat.panes["p"]["workspace_id"], "w")
        self.assertFalse(hs.index_snapshot(None))

    def test_docker(self):
        d = hs.parse_docker_ps(DOCKER_PS)
        self.assertEqual(d[5432], ("db", "db (postgres:16)"))
        self.assertEqual(sorted(p for p in d if 8080 <= p <= 8082), [8080, 8081, 8082])
        self.assertEqual(d[8081][1], "web")  # image name already in the container name
        self.assertEqual(hs.parse_docker_ps("app-web-1\tweb\t0.0.0.0:3000->3000/tcp")[3000][1],
                         "app-web-1")

    def test_basename(self):
        self.assertEqual(hs.basename("-zsh"), "zsh")
        self.assertEqual(hs.basename("/usr/bin/python3 -m x"), "python3")
        self.assertEqual(hs.basename(
            "/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app"
            "/Contents/MacOS/Code Helper (Plugin) --type=x"), "Code Helper (Plugin)")
        self.assertEqual(hs.proc_name("node /usr/local/bin/claude --x"), "claude")

    def test_format(self):
        self.assertEqual(hs.fmt_uptime("12:34"), "12m")
        self.assertEqual(hs.fmt_uptime("01:02:03"), "1h02")
        self.assertEqual(hs.fmt_uptime("3-04:00:00"), "3d4h")
        self.assertEqual(hs.fit_ports([3000, 5173], 22), ":3000 :5173")
        s = hs.fit_ports(list(range(3000, 3010)), 18)
        self.assertLessEqual(len(s), 18)
        self.assertEqual(s, ":3000 :3001 +8")
        self.assertEqual(hs.exposure_of("[::1]"), "local")
        self.assertEqual(hs.exposure_of("*"), "any")
        self.assertEqual(hs.exposure_of("192.168.1.4"), "lan")


class Attribution(unittest.TestCase):
    def test_live_ancestry(self):
        by, _, _ = build(False)
        s = by[220]
        self.assertEqual((s.status, s.via, s.pane_id), ("live", "ancestry", "p1"))
        self.assertEqual((s.workspace, s.tab, s.pane), ("web", "dev", "vite"))
        self.assertEqual(s.spawned_by, "claude")
        self.assertEqual(s.ports, [5173])
        self.assertEqual(s.exposure, "local")
        self.assertEqual(s.chain[-1], "zsh(200)")
        self.assertEqual(s.origin, "herdr")

    def test_orphans(self):
        by, _, _ = build(False)
        self.assertEqual(by[240].status, "orphan")
        self.assertIn("pane p_dead closed or moved", by[240].note)
        self.assertIn("launchd", by[240].note)
        self.assertEqual(by[240].workspace, "web")
        self.assertEqual(by[250].status, "orphan")
        self.assertIn("w_gone is gone", by[250].note)
        self.assertEqual(by[260].status, "orphan")  # herdr descendant, no pane
        self.assertEqual(by[240].exposure, "any")

    def test_external_hidden_by_default(self):
        by, _, _ = build(False)
        self.assertEqual(set(by), {220, 230, 240, 250, 260})

    def test_gui_app_and_agent_internals(self):
        by, _, _ = build(True)
        self.assertEqual(by[320].status, "external")
        self.assertEqual(by[320].note, "GUI app launched from a herdr pane")
        self.assertEqual(by[310].origin, "agent")

    def test_classification(self):
        by, order, _ = build(True)
        self.assertEqual(by[280].origin, "system")
        self.assertEqual(by[300].origin, "docker")
        self.assertEqual(by[300].containers, ["db (postgres:16)"])
        self.assertEqual(by[290].origin, "service")
        self.assertEqual(by[290].runtime, "redis")
        self.assertEqual(by[330].origin, "dev")   # zsh in chain
        self.assertEqual(by[230].runtime, "python")
        self.assertEqual(by[270 if 270 in by else 320].origin, "app")
        statuses = [by[p].status for p in order]
        self.assertEqual(statuses, sorted(statuses, key=hs.STATUS_ORDER.get))

    def test_tokens(self):
        by, _, snap = build(False)
        t = hs.compute_tokens(list(by.values()), snap)
        self.assertEqual(t[("workspace", "w1", "ports")], ":5173 :8000")
        self.assertEqual(t[("workspace", "w1", "orphans")], "⚠ 1 orphan")
        self.assertEqual(t[("workspace", "w2", "ports")], "")
        self.assertEqual(t[("pane", "p1", "ports")], ":5173 :8000")
        self.assertEqual(t[("pane", "p2", "ports")], "")

    def test_publisher_change_detection(self):
        pub = hs.Publisher(16)
        k_ws, k_pane = ("workspace", "w1", "ports"), ("pane", "p2", "ports")
        pub.sent = {k_ws: (":1", 100.0), k_pane: ("", 0.0)}
        self.assertFalse(pub.due(k_ws, ":1", 105.0))
        self.assertTrue(pub.due(k_ws, ":1", 109.0))
        self.assertTrue(pub.due(k_ws, ":2", 101.0))
        self.assertFalse(pub.due(k_pane, "", 1e9))

    def test_kill_refusals(self):
        hs.LAST = dict(hs.LAST, shells={200: "p1"})
        self.assertTrue(hs.kill_refusal(1, "launchd"))
        self.assertTrue(hs.kill_refusal(100, "/opt/herdr/bin/herdr server"))
        self.assertTrue(hs.kill_refusal(200, "-zsh"))
        self.assertTrue(hs.kill_refusal(280, "/usr/libexec/rapportd"))
        self.assertFalse(hs.kill_refusal(220, "node vite"))


class Watcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["HERDR_PLUGIN_STATE_DIR"] = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_lock_singleton_keeps_pid(self):
        self.assertFalse(hs.watcher_running())
        f = hs.try_lock()
        f.seek(0)
        f.truncate()
        f.write("4242\n")
        f.flush()
        self.assertTrue(hs.watcher_running())
        self.assertIsNone(hs.try_lock())  # loser must not wipe the pid
        with open(hs.lock_path()) as g:
            self.assertEqual(g.read(), "4242\n")
        f.close()
        self.assertFalse(hs.watcher_running())


class PanelTable(unittest.TestCase):
    def srv(self, **kw):
        base = dict(pid=123, ports=[3000], name="node", cmd="node x", cwd=hs.HOME + "/p",
                    uptime="01:00")
        base.update(kw)
        return hs.Server(**base)

    def test_short_cmd(self):
        self.assertEqual(hs.short_cmd("/usr/local/bin/node /a/b/node_modules/.bin/vite --port 5173"),
                         "…/node …/vite --port 5173")
        self.assertEqual(hs.short_cmd("bun --watch server/index.ts"), "bun --watch server/index.ts")

    def test_space_and_tab(self):
        live = self.srv(status="live", workspace="generic", tab="main")
        orphan = self.srv(status="orphan", workspace="generic")
        ext = self.srv()
        self.assertEqual((hs.panel_space(live), hs.panel_tab(live)), ("generic", "main"))
        self.assertEqual((hs.panel_space(orphan), hs.panel_tab(orphan)),
                         ("⚠ generic", "(pane gone)"))
        self.assertEqual((hs.panel_space(ext), hs.panel_tab(ext)), ("-", "-"))
        ext.origin = "docker"
        self.assertEqual(hs.panel_space(ext), "(docker)")

    def test_widths_fill_the_screen(self):
        servers = [self.srv(status="live", workspace="generic", tab="main")]
        for w in (80, 120, 200):
            widths = hs.panel_widths(servers, w)
            self.assertEqual(len(widths), len(hs.PANEL_COLS))
            self.assertEqual(sum(widths) + hs.PANEL_GAP * (len(widths) - 1), w)


    def test_panel_filters_use_pane_status(self):
        docker_in_pane = self.srv(status="live", origin="docker")
        self.assertTrue(hs.panel_match(docker_in_pane, "herdr"))
        self.assertTrue(hs.panel_match(docker_in_pane, "useful"))
        self.assertFalse(hs.panel_match(docker_in_pane, "orphans"))
        agent = self.srv(origin="agent")
        self.assertFalse(hs.panel_match(agent, "useful"))
        self.assertTrue(hs.panel_match(agent, "all"))

    def test_panel_herdr_filter_skips_agent_ports(self):
        self.assertFalse(hs.panel_match(self.srv(status="live", origin="agent"), "herdr"))

    def test_vm_forwarder(self):
        self.assertTrue(hs.is_vm_forwarder(
            "/Applications/Docker.app/Contents/MacOS/com.docker.backend services"))
        self.assertTrue(hs.is_vm_forwarder("/opt/homebrew/bin/colima start"))
        self.assertFalse(hs.is_vm_forwarder("node /Users/me/dev/lima-app/server.js"))

    def test_never_signal_container_runtime(self):
        for cmd in ("/Applications/Docker.app/Contents/MacOS/com.docker.backend services",
                    "/Applications/OrbStack.app/Contents/MacOS/OrbStack",
                    "/opt/homebrew/bin/colima daemon"):
            self.assertIn("container runtime", hs.kill_refusal(4242, cmd))
        self.assertEqual(hs.kill_refusal(4242, "node /Users/me/dev/lima-app/server.js"), "")

    def test_name_level_drops_process_column(self):
        servers = [self.srv(status="live", workspace="generic", tab="main")]
        widths = hs.panel_widths(servers, 120, "name")
        self.assertEqual(widths[1], 0)
        shown = [cw for cw in widths if cw]
        self.assertEqual(sum(shown) + hs.PANEL_GAP * (len(shown) - 1), 120)
        self.assertGreater(hs.panel_widths(servers, 120, "full")[1],
                           hs.panel_widths(servers, 120, "short")[1])

    def test_detail_lines(self):
        live = self.srv(status="live", workspace="generic", tab="main", pane="dev",
                        pane_agent="claude", chain=["zsh(10)"], origin="herdr", why="w")
        text = [t for t, _ in hs.panel_detail_lines(live)]
        self.assertIn("chain  node(123) ← zsh(10)", text)
        self.assertIn("pane   generic › main › dev  [claude]", text)
        orphan = self.srv(status="orphan", note="pane p1 is gone", origin="orphan", why="x")
        self.assertIn(("note   pane p1 is gone", "warn"), hs.panel_detail_lines(orphan))


class ConfigTests(unittest.TestCase):
    SAMPLE = """
# comment
[useful]
origins = ["herdr", "dev"]   # trailing comment
always = [
  "Ollama",   # names are case-insensitive
  11434,
]
never = ["spotify", 7000]
"""

    def srv(self, **kw):
        base = dict(pid=1, ports=[3000], name="node", cmd="node x", cwd="/p", uptime="01:00",
                    origin="dev")
        base.update(kw)
        return hs.Server(**base)

    def test_mini_toml_matches_tomllib(self):
        self.assertEqual(hs.mini_toml(self.SAMPLE), tomllib.loads(self.SAMPLE))
        self.assertEqual(hs.mini_toml(hs.CONFIG_TEMPLATE), tomllib.loads(hs.CONFIG_TEMPLATE))
        self.assertEqual(hs.mini_toml('[useful]\nalways = ["a#b"]'), {"useful": {"always": ["a#b"]}})
        with self.assertRaises(ValueError):
            hs.mini_toml("[useful]\nalways = [1, 2")

    def test_defaults_without_file(self):
        cfg = hs.Config()
        self.assertEqual(hs.useful_verdict(self.srv(origin="dev"), cfg)[0], True)
        self.assertEqual(hs.useful_verdict(self.srv(origin="app"), cfg)[0], False)

    def test_verdict_precedence(self):
        cfg = hs.config_from(tomllib.loads(self.SAMPLE))
        self.assertEqual(cfg.error, "")
        v = hs.useful_verdict
        self.assertEqual(v(self.srv(origin="service"), cfg)[0], False)  # not in origins
        self.assertEqual(v(self.srv(name="ollama", origin="app"), cfg),
                         (True, "config always: ollama"))
        self.assertEqual(v(self.srv(ports=[11434], origin="app"), cfg),
                         (True, "config always: port 11434"))
        self.assertEqual(v(self.srv(name="Spotify", origin="dev"), cfg),
                         (False, "config never: Spotify"))
        # never beats always
        self.assertEqual(v(self.srv(name="ollama", ports=[7000]), cfg)[0], False)

    def test_bad_config_reports_and_keeps_valid_parts(self):
        cfg = hs.config_from({"useful": {"origins": ["dev", "nope"], "always": [1.5],
                                         "colour": 1}, "extra": {}})
        self.assertIn("unknown ['nope']", cfg.error)
        self.assertIn("useful.colour", cfg.error)
        self.assertIn("[extra]", cfg.error)
        self.assertIn("useful.always", cfg.error)
        self.assertEqual(cfg.origins, ("dev",))

    def test_load_config_from_plugin_dir(self):
        with tempfile.TemporaryDirectory() as d:
            old = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
            os.environ["HERDR_PLUGIN_CONFIG_DIR"] = d
            hs._CONFIG.update(key=None, checked=0.0)
            try:
                self.assertFalse(hs.load_config().exists)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(hs.main(["config", "--init"]), 0)
                hs._CONFIG["checked"] = 0.0
                cfg = hs.load_config()
                self.assertTrue(cfg.exists)
                self.assertEqual(cfg.error, "")
                self.assertEqual(cfg.origins, hs.USEFUL)
                with open(hs.config_path(), "w") as f:
                    f.write("[useful]\norigins = [")
                hs._CONFIG["checked"] = 0.0
                self.assertIn("can't read config", hs.load_config().error)
            finally:
                if old is None:
                    os.environ.pop("HERDR_PLUGIN_CONFIG_DIR", None)
                else:
                    os.environ["HERDR_PLUGIN_CONFIG_DIR"] = old
                hs._CONFIG.update(key=None, checked=0.0)


class Manifest(unittest.TestCase):
    def test_manifest(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "herdr-plugin.toml")
        with open(path, "rb") as f:
            m = tomllib.load(f)
        self.assertEqual({a["id"] for a in m["actions"]},
                         {"open", "popup", "machine", "start-watcher", "stop-watcher"})
        self.assertEqual({e["on"] for e in m["events"]},
                         {"workspace.focused", "tab.focused", "pane.created",
                          "pane.agent_detected"})
        for p in m["panes"]:
            if p["placement"] != "popup":
                self.assertNotIn("width", p)
        for entry in m["actions"] + m["events"] + m["startup"] + m["panes"]:
            self.assertEqual(entry["command"][:2], ["python3", "herdr_servers.py"])
            hs_args = entry["command"][2:]
            # every command must parse with the real CLI parser
            self.assertIn(hs_args[0], ("open", "ensure", "stop", "watch", "ui"))


if __name__ == "__main__":
    unittest.main()
