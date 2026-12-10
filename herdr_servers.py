#!/usr/bin/env python3
"""herdr-servers: find the dev servers your Herdr panes started, spot orphans, kill safely.

Single file, standard library only (Python 3.9+). Needs `lsof` and `ps`; uses `docker`,
a clipboard tool and `open`/`xdg-open` when present. See SPEC.md for the full contract.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

VERSION = "0.2.0"
SOURCE = "herdr-servers"
HOME = os.path.expanduser("~")
IS_MAC = sys.platform == "darwin"

AGENTS = {"claude", "codex", "gemini", "opencode", "amp", "aider", "cursor-agent", "pi", "droid"}
DOCKER_MARKERS = ("com.docker", "vpnkit", "docker-proxy", "Docker Desktop", "/Docker.app/",
                  "OrbStack", "orbstack", "colima", "lima", "rancher", "podman", "gvproxy")
SYSTEM_NAMES = {"rapportd", "ControlCe", "ControlCenter", "sharingd", "identityservicesd",
                "airportd", "WiFiAgent", "mDNSResponder", "cupsd", "launchd", "remoted",
                "ssh-agent", "sshd", "screensharingd", "ARDAgent", "netbiosd", "smbd",
                "AirPlayXPCHelper"}
SYSTEM_PREFIXES = ("/System/", "/usr/libexec/", "/usr/sbin/", "/sbin/", "/Library/Apple/")
IDE_MARKERS = ("Code Helper", "Visual Studio Code", "Cursor", "IntelliJ", "WebStorm", "PyCharm",
               "GoLand", "Zed", "Xcode", "JetBrains")
SHELLS = {"fish", "zsh", "bash", "sh", "dash", "nu", "tmux", "screen", "zellij", "login", "sshd",
          "Terminal", "iTerm2", "Ghostty", "ghostty", "Alacritty", "alacritty", "kitty",
          "WezTerm", "wezterm-gui", "Warp", "stable"}
RUNTIMES = {"node": "node", "nodejs": "node", "tsx": "node", "vite": "node", "next-server": "node",
            "esbuild": "node", "bun": "bun", "deno": "deno", "uvicorn": "python",
            "gunicorn": "python", "flask": "python", "ruby": "ruby", "puma": "ruby",
            "rails": "ruby", "java": "java", "go": "go", "php": "php", "php-fpm": "php",
            "dotnet": "dotnet", "cargo": "rust", "beam.smp": "erlang", "postgres": "postgres",
            "redis-server": "redis", "mysqld": "mysql", "mongod": "mongo", "nginx": "nginx",
            "caddy": "caddy"}
ARG_HINTS = (("python", ("uvicorn", "gunicorn", "flask", "django", "manage.py", "http.server",
                         "fastapi")),
             ("node", ("vite", "next", "webpack", "nuxt", "astro", "express", "npm", "pnpm",
                       "yarn")),
             ("bun", ("bun",)))
DAEMON_RUNTIMES = {"postgres", "redis", "mysql", "mongo", "nginx", "caddy"}
RANK = {"herdr": 0, "orphan": 1, "dev": 2, "docker": 3, "service": 4, "agent": 5, "app": 6,
        "system": 7}
# Default `useful` origins; config.toml [useful] origins overrides it.
USEFUL = ("herdr", "orphan", "dev", "docker", "service")
STATUS_ORDER = {"live": 0, "orphan": 1, "external": 2}
EXPOSURE_ORDER = {"local": 0, "lan": 1, "any": 2}


# --------------------------------------------------------------------------- environment

def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or "herdr"


def plugin_id() -> str:
    return os.environ.get("HERDR_PLUGIN_ID") or SOURCE


def plugin_root() -> str:
    return os.environ.get("HERDR_PLUGIN_ROOT") or os.path.dirname(os.path.abspath(__file__))


def state_dir() -> str:
    d = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if not d:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state")
        d = os.path.join(base, SOURCE)
    os.makedirs(d, exist_ok=True)
    return d


# --------------------------------------------------------------------------- config

CONFIG_TEMPLATE = """\
# herdr-servers config. Changes apply on the next scan; no restart needed.

[useful]
# Origins the `useful` filter shows. All origins:
#   herdr orphan dev docker service agent app system
origins = ["herdr", "orphan", "dev", "docker", "service"]

# Always / never count as useful, whatever the origin. Strings are process names
# (as in the NAME column, case-insensitive); numbers are ports. `never` wins.
always = []   # e.g. ["ollama", "ngrok", 11434]
never = []    # e.g. ["Spotify", "Figma", 7000]
"""


def config_dir() -> str:
    d = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if d:
        return d
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
    return os.path.join(base, "herdr", "plugins", "config", SOURCE)


def config_path() -> str:
    return os.path.join(config_dir(), "config.toml")


def _strip_comment(line: str) -> str:
    in_str = False
    for i, c in enumerate(line):
        if c == '"' and (i == 0 or line[i - 1] != "\\"):
            in_str = not in_str
        elif c == "#" and not in_str:
            return line[:i]
    return line


def mini_toml(text: str) -> dict:
    """The TOML subset this config uses, for Pythons without tomllib (< 3.11): [tables],
    and key = string | integer | boolean | array of those (arrays may span lines)."""
    out: dict = {}
    table = out
    pending = ""
    for n, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw).strip()
        if pending:
            line = pending + " " + line
            pending = ""
        if not line:
            continue
        if line.startswith("[") and "=" not in line:
            name = line.strip("[] ")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise ValueError(f"line {n}: unsupported table header {line!r}")
            table = out.setdefault(name, {})
            continue
        key, sep, value = line.partition("=")
        if not sep:
            raise ValueError(f"line {n}: expected key = value")
        value = value.strip()
        if value.count("[") > value.count("]"):
            pending = line
            continue
        value = re.sub(r",\s*]", "]", value)  # TOML allows a trailing comma, JSON doesn't
        try:
            table[key.strip()] = json.loads(value)
        except ValueError:
            raise ValueError(f"line {n}: can't read value {value!r}") from None
    if pending:
        raise ValueError("unterminated array")
    return out


def parse_toml(text: str) -> dict:
    try:
        import tomllib
    except ImportError:
        return mini_toml(text)
    return tomllib.loads(text)


@dataclass
class Config:
    origins: Tuple[str, ...] = USEFUL
    always_names: frozenset = frozenset()
    always_ports: frozenset = frozenset()
    never_names: frozenset = frozenset()
    never_ports: frozenset = frozenset()
    path: str = ""
    exists: bool = False
    error: str = ""


def config_from(data: dict, path: str = "") -> Config:
    """Validate a parsed config. Problems are collected in .error; valid parts still apply."""
    cfg = Config(path=path, exists=True)
    errors: List[str] = []
    useful = data.get("useful", {})
    for k in set(data) - {"useful"}:
        errors.append(f"unknown section [{k}]")
    if not isinstance(useful, dict):
        useful = {}
        errors.append("[useful] must be a table")
    for k in set(useful) - {"origins", "always", "never"}:
        errors.append(f"unknown key useful.{k}")
    if "origins" in useful:
        origins = useful["origins"]
        bad = [o for o in origins if o not in RANK] if isinstance(origins, list) else [origins]
        if bad:
            errors.append(f"useful.origins: unknown {bad}; known: {' '.join(RANK)}")
        if isinstance(origins, list):
            cfg.origins = tuple(o for o in origins if o in RANK)
    for key in ("always", "never"):
        items = useful.get(key, [])
        if not isinstance(items, list):
            errors.append(f"useful.{key} must be a list")
            continue
        names = frozenset(i.lower() for i in items if isinstance(i, str))
        ports = frozenset(i for i in items if isinstance(i, int) and not isinstance(i, bool))
        if len(names) + len(ports) != len(set(map(str, items))):
            errors.append(f"useful.{key}: entries must be process names or port numbers")
        setattr(cfg, f"{key}_names", names)
        setattr(cfg, f"{key}_ports", ports)
    cfg.error = "; ".join(errors)
    return cfg


_CONFIG: dict = {"key": None, "cfg": Config(), "checked": 0.0}


def load_config() -> Config:
    """The current config, re-read when the file changes (checked at most once a second)."""
    now = time.time()
    if now - _CONFIG["checked"] < 1.0 and _CONFIG["key"] is not None:
        return _CONFIG["cfg"]
    _CONFIG["checked"] = now
    path = config_path()
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (path, None, None)
    if key == _CONFIG["key"]:
        return _CONFIG["cfg"]
    if key[1] is None:
        cfg = Config(path=path)
    else:
        try:
            with open(path, encoding="utf-8") as f:
                cfg = config_from(parse_toml(f.read()), path)
        except (OSError, ValueError, UnicodeDecodeError) as e:
            cfg = Config(path=path, exists=True, error=f"can't read config: {e}")
    _CONFIG["key"], _CONFIG["cfg"] = key, cfg
    return cfg


def useful_verdict(s: "Server", cfg: Optional[Config] = None) -> Tuple[bool, str]:
    """Is this server `useful`, and why. never > always > origins."""
    cfg = cfg or load_config()
    name = s.name.lower()
    if name in cfg.never_names:
        return False, f"config never: {s.name}"
    hit = [p for p in s.ports if p in cfg.never_ports]
    if hit:
        return False, f"config never: port {hit[0]}"
    if name in cfg.always_names:
        return True, f"config always: {s.name}"
    hit = [p for p in s.ports if p in cfg.always_ports]
    if hit:
        return True, f"config always: port {hit[0]}"
    if s.origin in cfg.origins:
        return True, f"origin {s.origin} is useful"
    return False, f"origin {s.origin} is not in useful.origins"


def socket_path() -> str:
    p = os.environ.get("HERDR_SOCKET_PATH")
    if p:
        return p
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
    return os.path.join(base, "herdr", "herdr.sock")


def run(cmd: List[str], timeout: float = 10) -> str:
    """Run without a shell; return stdout, or "" on any failure. Non-zero exit still
    returns output (lsof exits 1 when some selector matched nothing)."""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=timeout)
        return p.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def herdr(*args: str, timeout: float = 5) -> Optional[dict]:
    out = run([herdr_bin(), *args], timeout=timeout)
    if not out.strip():
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    if isinstance(data, dict) and "result" in data:
        return data["result"]
    return data


def herdr_quiet(*args: str, timeout: float = 5) -> bool:
    try:
        return subprocess.run([herdr_bin(), *args], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                              timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def find_key(obj, key):
    """Depth-first search for the first value under `key` in nested JSON."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


# --------------------------------------------------------------------------- helpers

def basename(cmd: str) -> str:
    """argv0's basename, login-shell '-' stripped; .app bundle names keep their spaces."""
    cmd = cmd.strip()
    if not cmd:
        return ""
    m = re.match(r"(.*?)/([^/]+)\.app/Contents/MacOS/(.*)", cmd)
    if m:
        bundle, rest = m.group(2), m.group(3)
        exe = None
        # Helper executables share (a prefix of) the bundle's name, which may contain spaces.
        for cand in (bundle, bundle.split(" (")[0]):
            if rest == cand or rest.startswith(cand + " "):
                exe = cand
                break
        if exe is None:
            exe = rest.split()[0] if rest.split() else bundle
        return exe
    argv0 = cmd.split()[0]
    return os.path.basename(argv0).lstrip("-")


def proc_name(cmd: str) -> str:
    """basename, but `node /x/bin/claude` style launches resolve to the script's name."""
    name = basename(cmd)
    if name in ("node", "bun", "deno") or name.startswith("python"):
        parts = cmd.split()
        if len(parts) > 1 and not parts[1].startswith("-"):
            script = os.path.basename(parts[1])
            if script in AGENTS:
                return script
    return name


def tilde(path: str) -> str:
    if path and (path == HOME or path.startswith(HOME + "/")):
        return "~" + path[len(HOME):]
    return path or ""


def fmt_uptime(etime: str) -> str:
    """ps etime `[[dd-]hh:]mm:ss` -> Nm / NhMM / NdNh."""
    try:
        days = 0
        if "-" in etime:
            d, etime = etime.split("-", 1)
            days = int(d)
        parts = [int(x) for x in etime.split(":")]
        while len(parts) < 3:
            parts.insert(0, 0)
        h, m, _ = parts
    except ValueError:
        return etime or "-"
    if days:
        return f"{days}d{h}h"
    if h:
        return f"{h}h{m:02d}"
    return f"{m}m"


def fit_ports(ports: List[int], width: int) -> str:
    labels = [f":{p}" for p in ports]
    full = " ".join(labels)
    if len(full) <= width:
        return full
    for n in range(len(labels) - 1, -1, -1):
        s = " ".join(labels[:n])
        suffix = f" +{len(labels) - n}" if n else f"+{len(labels)}"
        if len(s) + len(suffix) <= width:
            return s + suffix
    return f"+{len(labels)}"[:width]


def exposure_of(bind: str) -> str:
    b = bind.strip("[]")
    if b in ("127.0.0.1", "::1", "localhost") or b.startswith("127."):
        return "local"
    if b in ("*", "0.0.0.0", "::", ""):
        return "any"
    return "lan"


def is_herdr_server(cmd: str) -> bool:
    parts = cmd.split()
    return bool(parts) and basename(cmd) == "herdr" and "server" in parts[1:3]


def is_system_cmd(cmd: str) -> bool:
    return cmd.startswith(SYSTEM_PREFIXES)


# --------------------------------------------------------------------------- collection

ENV_RE = re.compile(r"HERDR_(PANE|TAB|WORKSPACE)_ID=(\S+)")


def parse_ps(out: str) -> Dict[int, dict]:
    procs: Dict[int, dict] = {}
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        procs[pid] = {"ppid": ppid, "etime": parts[2], "cmd": parts[3] if len(parts) > 3 else "",
                      "env": {}}
    return procs


def parse_ps_env(out: str, procs: Dict[int, dict]) -> None:
    for line in out.splitlines():
        if "HERDR_" not in line:
            continue
        parts = line.split(None, 1)
        try:
            pid = int(parts[0])
        except (ValueError, IndexError):
            continue
        if pid not in procs:
            continue
        env = {}
        for kind, val in ENV_RE.findall(line):
            env.setdefault(kind.lower(), val)
        procs[pid]["env"] = env


def read_procs() -> Dict[int, dict]:
    procs = parse_ps(run(["ps", "-axwwo", "pid=,ppid=,etime=,command="]))
    env_cmd = (["ps", "-axww", "-E", "-o", "pid=,command="] if IS_MAC
               else ["ps", "-axww", "e", "-o", "pid=,command="])
    parse_ps_env(run(env_cmd), procs)
    return procs


def parse_lsof(out: str) -> Tuple[List[dict], Dict[int, str]]:
    rows: List[dict] = []
    cwds: Dict[int, str] = {}
    pid, comm, fd = None, "", ""
    for line in out.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            try:
                pid = int(val)
            except ValueError:
                pid = None
            comm, fd = "", ""
        elif tag == "c":
            comm = val
        elif tag == "f":
            fd = val
        elif tag == "n" and pid is not None:
            if fd == "cwd":
                cwds[pid] = val
            elif "->" not in val and ":" in val:
                bind, _, port = val.rpartition(":")
                if port.isdigit():
                    rows.append({"pid": pid, "comm": comm, "bind": bind.strip("[]"),
                                 "port": int(port)})
    return rows, cwds


def read_listeners() -> Tuple[List[dict], Dict[int, str]]:
    # lsof ORs selectors: one call yields listening sockets and every process's cwd.
    return parse_lsof(run(["lsof", "-nP", "-w", "-F", "pcfn", "-iTCP", "-sTCP:LISTEN",
                           "-d", "cwd"], timeout=12))


@dataclass
class Snap:
    ws_order: List[str] = field(default_factory=list)
    workspaces: Dict[str, dict] = field(default_factory=dict)
    tabs: Dict[str, dict] = field(default_factory=dict)
    panes: Dict[str, dict] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.workspaces)

    def ws_label(self, wid: str) -> str:
        w = self.workspaces.get(wid)
        return (w or {}).get("label") or wid or ""

    def tab_label(self, tid: str) -> str:
        t = self.tabs.get(tid)
        return (t or {}).get("label") or tid or ""


def _label(d: dict, *keys: str) -> str:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _agent_of(p: dict) -> str:
    for k in ("agent", "detected_agent", "agent_name"):
        v = p.get(k)
        if isinstance(v, str) and v:
            return v
        if isinstance(v, dict):
            n = _label(v, "name", "kind", "id", "label")
            if n:
                return n
    return ""


def index_snapshot(raw) -> Snap:
    """Normalise `herdr api snapshot` into lookups. Accepts both nested
    (workspaces[].tabs[].panes[]) and flat (workspaces/tabs/panes with parent ids) shapes."""
    snap = Snap()
    if not isinstance(raw, dict):
        return snap
    if "snapshot" in raw and isinstance(raw["snapshot"], dict):
        raw = raw["snapshot"]

    def add_pane(p, tid, wid):
        pid = str(p.get("id") or p.get("pane_id") or "")
        if not pid:
            return
        snap.panes[pid] = {
            "id": pid,
            "tab_id": str(p.get("tab_id") or tid or ""),
            "workspace_id": str(p.get("workspace_id") or wid or ""),
            "label": _label(p, "label", "terminal_title_stripped", "title") or pid,
            "agent": _agent_of(p),
        }

    def add_tab(t, wid):
        tid = str(t.get("id") or t.get("tab_id") or "")
        if not tid:
            return
        wid = str(t.get("workspace_id") or wid or "")
        snap.tabs[tid] = {"id": tid, "workspace_id": wid,
                          "label": _label(t, "label", "name", "title") or tid}
        for p in t.get("panes") or []:
            if isinstance(p, dict):
                add_pane(p, tid, wid)

    for w in raw.get("workspaces") or []:
        if not isinstance(w, dict):
            continue
        wid = str(w.get("id") or w.get("workspace_id") or "")
        if not wid:
            continue
        snap.ws_order.append(wid)
        snap.workspaces[wid] = {"id": wid, "label": _label(w, "label", "name", "title") or wid}
        for t in w.get("tabs") or []:
            if isinstance(t, dict):
                add_tab(t, wid)
        for p in w.get("panes") or []:
            if isinstance(p, dict):
                add_pane(p, None, wid)
    for t in raw.get("tabs") or []:
        if isinstance(t, dict):
            add_tab(t, None)
    for p in raw.get("panes") or []:
        if isinstance(p, dict):
            add_pane(p, None, None)
    # Fill pane workspace ids from their tabs when only tab_id was given.
    for p in snap.panes.values():
        if not p["workspace_id"] and p["tab_id"] in snap.tabs:
            p["workspace_id"] = snap.tabs[p["tab_id"]]["workspace_id"]
    return snap


def read_herdr() -> Tuple[Snap, Dict[int, str]]:
    snap = index_snapshot(herdr("api", "snapshot"))
    shells: Dict[int, str] = {}
    if not snap:
        return snap, shells

    def info(pane_id):
        r = herdr("pane", "process-info", "--pane", pane_id)
        v = find_key(r, "shell_pid") if r is not None else None
        try:
            return pane_id, int(v)
        except (TypeError, ValueError):
            return pane_id, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for pane_id, spid in ex.map(info, list(snap.panes)):
            if spid:
                shells[spid] = pane_id
    return snap, shells


_DOCKER_CACHE: Tuple[float, Dict[int, Tuple[str, str]]] = (0.0, {})
_DOCKER_PORT_RE = re.compile(r":(\d+)(?:-(\d+))?->")


def parse_docker_ps(out: str) -> Dict[int, Tuple[str, str]]:
    """host_port -> (container name, display label)."""
    result: Dict[int, Tuple[str, str]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name, image, ports = parts[0], parts[1], parts[2]
        img = image.split("@")[0]
        short = img.rsplit("/", 1)[-1].split(":")[0]
        label = name if short and short in name else f"{name} ({image})"
        for a, b in _DOCKER_PORT_RE.findall(ports):
            lo = int(a)
            hi = int(b) if b else lo
            if hi < lo or hi - lo >= 512:
                hi = lo
            for p in range(lo, hi + 1):
                result.setdefault(p, (name, label))
    return result


def read_docker() -> Dict[int, Tuple[str, str]]:
    global _DOCKER_CACHE
    at, cached = _DOCKER_CACHE
    if time.time() - at < 15:
        return cached
    data: Dict[int, Tuple[str, str]] = {}
    if shutil.which("docker"):
        data = parse_docker_ps(run(["docker", "ps", "--format",
                                    "{{.Names}}\t{{.Image}}\t{{.Ports}}"], timeout=4))
    _DOCKER_CACHE = (time.time(), data)
    return data


# --------------------------------------------------------------------------- model

@dataclass
class Server:
    pid: int
    ports: List[int]
    name: str
    cmd: str
    cwd: str
    uptime: str
    exposure: str = "local"
    status: str = "external"
    via: str = ""
    pane_id: str = ""
    tab_id: str = ""
    workspace_id: str = ""
    workspace: str = ""
    tab: str = ""
    pane: str = ""
    pane_agent: str = ""
    spawned_by: str = ""
    chain: List[str] = field(default_factory=list)
    note: str = ""
    origin: str = ""
    runtime: str = "-"
    why: str = ""
    containers: List[str] = field(default_factory=list)


# Raw tables from the last scan, replaced atomically; the tree view reads them.
LAST: dict = {"procs": {}, "shells": {}, "ports": {}, "cwds": {}, "snap": Snap(),
              "docker": {}}


def walk_up(pid: int, procs: Dict[int, dict], shells: Dict[int, str]) -> dict:
    chain: List[str] = []
    spawned = ""
    pane = None
    reached_init = False
    herdr_anc = False
    seen = {pid}
    cur = procs.get(pid, {}).get("ppid", 0)
    while cur and cur not in seen:
        seen.add(cur)
        p = procs.get(cur)
        nm = proc_name(p["cmd"]) if p else "?"
        if cur in shells:
            chain.append(f"{nm}({cur})")
            pane = shells[cur]
            break
        if cur == 1:
            chain.append(f"{nm or 'init'}(1)")
            reached_init = True
            break
        if not p:
            break
        chain.append(f"{nm}({cur})")
        if not spawned and nm in AGENTS:
            spawned = nm
        if is_herdr_server(p["cmd"]):
            herdr_anc = True
        cur = p["ppid"]
    return {"chain": chain, "spawned_by": spawned, "pane": pane,
            "reached_init": reached_init, "herdr_ancestor": herdr_anc}


def detect_runtime(name: str, cmd: str) -> str:
    if name.startswith("python"):
        return "python"
    if name in RUNTIMES:
        return RUNTIMES[name]
    low = cmd.lower()
    for rt, hints in ARG_HINTS:
        for h in hints:
            if re.search(r"(^|[\s/])" + re.escape(h) + r"($|[\s.:/-])", low):
                return rt
    return "-"


def classify(s: Server, docker: Dict[int, Tuple[str, str]]) -> None:
    s.runtime = detect_runtime(s.name, s.cmd)
    chain_names = [c.rsplit("(", 1)[0] for c in s.chain]
    hay = s.cmd + " " + s.name
    if any(m in hay for m in DOCKER_MARKERS):
        s.origin, s.why = "docker", "port forwarder"
        s.containers = [docker[p][1] for p in s.ports if p in docker]
    elif s.name in AGENTS and not s.spawned_by:
        s.origin, s.why = "agent", "the agent's own internal port"
    elif s.status == "live":
        s.origin, s.why = "herdr", f"runs in pane {s.pane or s.pane_id} (matched by {s.via})"
    elif s.status == "orphan":
        s.origin, s.why = "orphan", s.note
    elif s.name in SYSTEM_NAMES or is_system_cmd(s.cmd):
        s.origin, s.why = "system", "macOS system binary"
    elif any(m in s.cmd for m in IDE_MARKERS) or any(m in c for c in s.chain
                                                     for m in IDE_MARKERS):
        s.origin, s.why = "app", "editor/IDE internal server"
    elif any(n in SHELLS for n in chain_names):
        s.origin, s.why = "dev", "descends from a shell outside herdr"
    elif (s.runtime != "-" and s.cwd.startswith(HOME + "/") and s.cwd != HOME
          and "/Library/" not in s.cwd):
        s.origin, s.why = "dev", "runtime running from a project dir"
    elif ".app/" in s.cmd or "/Applications/" in s.cmd or "/Library/" in s.cmd:
        s.origin, s.why = "app", "binary inside an app bundle"
    elif s.runtime in DAEMON_RUNTIMES or "/homebrew/" in s.cmd:
        s.origin, s.why = "service", "database or web daemon"
    else:
        s.origin, s.why = "service", "background process with no interactive ancestor"


def is_vm_forwarder(cmd: str) -> bool:
    """Docker Desktop, OrbStack, colima & co. Only argv0 is checked: a dev server whose
    project path happens to contain "lima" must not match."""
    argv0 = cmd.split()[0] if cmd.strip() else ""
    return any(m in argv0 for m in DOCKER_MARKERS)


def build_servers(rows: List[dict], cwds: Dict[int, str], procs: Dict[int, dict],
                  snap: Snap, shells: Dict[int, str], docker: Dict[int, Tuple[str, str]],
                  include_external: bool) -> List[Server]:
    by_pid: Dict[int, dict] = {}
    for r in rows:
        e = by_pid.setdefault(r["pid"], {"comm": r["comm"], "ports": set(), "exp": "local"})
        e["ports"].add(r["port"])
        x = exposure_of(r["bind"])
        if EXPOSURE_ORDER[x] > EXPOSURE_ORDER[e["exp"]]:
            e["exp"] = x
    servers: List[Server] = []
    for pid, e in by_pid.items():
        p = procs.get(pid, {"ppid": 0, "etime": "", "cmd": e["comm"], "env": {}})
        cmd = p["cmd"] or e["comm"]
        name = proc_name(cmd) or e["comm"]
        s = Server(pid=pid, ports=sorted(e["ports"]), name=name, cmd=cmd,
                   cwd=cwds.get(pid, ""), uptime=p["etime"], exposure=e["exp"])
        w = walk_up(pid, procs, shells)
        s.chain, s.spawned_by = w["chain"], w["spawned_by"]
        if s.spawned_by == name:
            s.spawned_by = ""  # an agent's own helper (claude under claude) is still internal
        env = p.get("env") or {}
        pane_id = shells.get(pid) or w["pane"]
        if pane_id and pane_id in snap.panes:
            s.status, s.via, s.pane_id = "live", "ancestry", pane_id
        elif env.get("pane") and is_vm_forwarder(cmd):
            # Docker Desktop/OrbStack/colima inherit the env of whatever pane started them,
            # but they forward ports for every container on the machine.
            s.note = "container port forwarder started from a herdr pane"
        elif env.get("pane") and "/Applications/" in cmd:
            s.note = "GUI app launched from a herdr pane"
        elif env.get("pane") and env["pane"] in snap.panes:
            s.status, s.via, s.pane_id = "live", "env", env["pane"]
            s.note = "attributed via HERDR_PANE_ID"
        elif env.get("pane"):
            s.status = "orphan"
            s.pane_id, s.tab_id, s.workspace_id = env["pane"], env.get("tab", ""), \
                env.get("workspace", "")
            if s.workspace_id in snap.workspaces:
                s.workspace = snap.ws_label(s.workspace_id)
                s.note = f"pane {s.pane_id} closed or moved"
                if w["reached_init"]:
                    s.note += "; re-parented to launchd"
            else:
                s.note = f"space {s.workspace_id or '?'} is gone"
        elif w["herdr_ancestor"]:
            s.status = "orphan"
            s.note = "under herdr server but no pane owns it"
        if s.status == "live":
            pane = snap.panes[s.pane_id]
            s.tab_id, s.workspace_id = pane["tab_id"], pane["workspace_id"]
            s.workspace = snap.ws_label(s.workspace_id)
            s.tab = snap.tab_label(s.tab_id)
            s.pane = pane["label"]
            s.pane_agent = pane["agent"]
        if s.name in AGENTS and not s.spawned_by and not include_external:
            continue  # agent internals (e.g. Claude's IDE/MCP port)
        if s.status == "external" and not include_external:
            continue
        classify(s, docker)
        servers.append(s)
    order = {w: i for i, w in enumerate(snap.ws_order)}
    servers.sort(key=lambda s: (STATUS_ORDER[s.status], order.get(s.workspace_id, 1 << 30),
                                s.tab_id, s.pane_id, s.ports[0] if s.ports else 0))
    return servers


def scan(include_external: bool = False) -> Tuple[List[Server], Snap]:
    """One full scan. ([], Snap()) means "no data", never "no servers"."""
    global LAST
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        f_procs = ex.submit(read_procs)
        f_lsof = ex.submit(read_listeners)
        f_herdr = ex.submit(read_herdr)
        procs = f_procs.result()
        rows, cwds = f_lsof.result()
        snap, shells = f_herdr.result()
    if not cwds or not snap:
        return [], Snap()
    docker = read_docker() if include_external else {}
    servers = build_servers(rows, cwds, procs, snap, shells, docker, include_external)
    ports: Dict[int, List[int]] = {}
    for r in rows:
        ports.setdefault(r["pid"], [])
        if r["port"] not in ports[r["pid"]]:
            ports[r["pid"]].append(r["port"])
    LAST = {"procs": procs, "shells": shells, "ports": ports, "cwds": cwds, "snap": snap,
            "docker": docker or LAST.get("docker", {})}
    return servers, snap


# --------------------------------------------------------------------------- kill

def signal_pid(pid: int, sig: int) -> str:
    try:
        os.kill(pid, sig)
        return f"sent {signal.Signals(sig).name} to {pid}"
    except ProcessLookupError:
        return f"pid {pid} already gone"
    except PermissionError:
        return f"not allowed to signal {pid}"
    except OSError as e:
        return f"kill {pid} failed: {e}"


def docker_action(container: str, hard: bool) -> str:
    verb = "kill" if hard else "stop"
    try:
        p = subprocess.run(["docker", verb, container], stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return f"docker {verb} failed: {e}"
    if p.returncode != 0:
        return f"docker {verb} failed: {p.stderr.decode(errors='replace').strip()[:80]}"
    return f"docker {verb} {container}: done"


# --------------------------------------------------------------------------- watcher

def lock_path() -> str:
    return os.path.join(state_dir(), "watch.lock")


def try_lock():
    f = open(lock_path(), "a+")  # never "w": that truncates the holder's pid
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def watcher_running() -> bool:
    try:
        with open(lock_path(), "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def log_err(msg: str) -> None:
    try:
        with open(os.path.join(state_dir(), "watch.err"), "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg.rstrip() + "\n")
    except OSError:
        pass


def compute_tokens(servers: List[Server], snap: Snap) -> Dict[Tuple[str, str, str], str]:
    """(kind, id, token) -> value, for every workspace and pane in the snapshot."""
    ws_ports: Dict[str, set] = {w: set() for w in snap.workspaces}
    ws_orphans: Dict[str, int] = {w: 0 for w in snap.workspaces}
    pane_ports: Dict[str, set] = {p: set() for p in snap.panes}
    for s in servers:
        if s.status == "live":
            ws_ports.setdefault(s.workspace_id, set()).update(s.ports)
            pane_ports.setdefault(s.pane_id, set()).update(s.ports)
        elif s.status == "orphan" and s.workspace_id in ws_orphans:
            ws_orphans[s.workspace_id] += 1
    out: Dict[Tuple[str, str, str], str] = {}
    for w in snap.workspaces:
        out[("workspace", w, "ports")] = fit_ports(sorted(ws_ports.get(w, ())), 22)
        n = ws_orphans.get(w, 0)
        out[("workspace", w, "orphans")] = f"⚠ {n} orphan" if n else ""
    for p in snap.panes:
        out[("pane", p, "ports")] = fit_ports(sorted(pane_ports.get(p, ())), 18)
    return out


class Publisher:
    def __init__(self, ttl_s: float):
        self.ttl_s = ttl_s
        self.sent: Dict[Tuple[str, str, str], Tuple[str, float]] = {}

    def due(self, key, value, now) -> bool:
        prev = self.sent.get(key)
        if prev is None or prev[0] != value:
            return True
        if key[0] == "pane" and not value:
            return False
        return now - prev[1] >= self.ttl_s / 2

    def publish(self, tokens: Dict[Tuple[str, str, str], str]) -> None:
        now = time.time()
        todo = [(k, v) for k, v in tokens.items() if self.due(k, v, now)]
        ttl_ms = str(int(self.ttl_s * 1000))

        def send(item):
            (kind, ident, token), value = item
            args = [kind, "report-metadata", ident, "--source", SOURCE, "--ttl-ms", ttl_ms]
            args += ["--token", f"{token}={value}"] if value else ["--clear-token", token]
            return item, herdr_quiet(*args)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            for (key, value), ok in ex.map(send, todo):
                if ok:
                    self.sent[key] = (value, now)


def watch_loop(interval: float) -> None:
    pub = Publisher(interval * 4)
    missing_since: Optional[float] = None
    while True:
        if os.path.exists(socket_path()):
            missing_since = None
        else:
            missing_since = missing_since or time.time()
            if time.time() - missing_since > 120:
                return
        try:
            servers, snap = scan(False)
            if snap:  # failed scan: publish nothing, let the old tokens ride their TTL
                tmp = os.path.join(state_dir(), "last.json.tmp")
                with open(tmp, "w") as f:
                    json.dump([asdict(s) for s in servers], f, indent=1)
                os.replace(tmp, os.path.join(state_dir(), "last.json"))
                pub.publish(compute_tokens(servers, snap))
        except Exception:  # never let one bad scan end the loop
            import traceback
            log_err(traceback.format_exc())
        time.sleep(interval)


def daemonize() -> None:
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    fd = os.open(os.devnull, os.O_RDWR)
    for i in (0, 1, 2):
        os.dup2(fd, i)
    if fd > 2:
        os.close(fd)


def cmd_watch(args) -> int:
    interval = float(os.environ.get("HERDR_SERVERS_INTERVAL") or 4)
    if args.daemon:
        if watcher_running():
            return 0
        daemonize()
    lock = try_lock()
    if lock is None:
        if not args.daemon:
            print("watcher already running", file=sys.stderr)
        return 0
    lock.seek(0)
    lock.truncate()
    lock.write(f"{os.getpid()}\n")
    lock.flush()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        watch_loop(interval)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_ensure(_args=None) -> int:
    if not watcher_running():
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "watch", "--daemon"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True,
                         cwd=plugin_root())
    return 0


def cmd_stop(_args=None) -> int:
    if not watcher_running():
        print("watcher not running")
        return 0
    try:
        with open(lock_path()) as f:
            pid = int(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        print("watcher running but its pid is unreadable", file=sys.stderr)
        return 1
    print(signal_pid(pid, signal.SIGTERM))
    return 0


# --------------------------------------------------------------------------- herdr actions

def focus_server(s: Server) -> str:
    if s.status == "orphan":
        return f"orphan: {s.note or 'its pane is gone'}; nothing to focus"
    if s.status != "live":
        return "not started from a herdr pane; nothing to focus"
    ok = herdr_quiet("tab", "focus", s.tab_id)
    if s.pane_agent:
        ok = herdr_quiet("agent", "focus", s.pane_id) and ok
    return f"focused {s.tab} › {s.pane}" if ok else "herdr focus failed"


def open_url(port: int) -> str:
    url = f"http://localhost:{port}"
    tool = shutil.which("open") if IS_MAC else shutil.which("xdg-open")
    if not tool:
        return f"no opener; {url}"
    try:
        subprocess.Popen([tool, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return f"opened {url}"
    except OSError as e:
        return f"open failed: {e}"


def copy_text(text: str) -> str:
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), timeout=3, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                return f"copied {text[:60]}"
            except (OSError, subprocess.SubprocessError):
                continue
    return f"no clipboard: {text[:80]}"


# --------------------------------------------------------------------------- curses UIs

C_GREEN, C_YELLOW, C_BLUE, C_CYAN, C_MAGENTA, C_RED = range(1, 7)
ORIGIN_COLOR = {"herdr": C_GREEN, "orphan": C_YELLOW, "dev": C_BLUE, "docker": C_CYAN,
                "service": C_MAGENTA}


class Quit(Exception):
    pass


class Scanner(threading.Thread):
    """Background rescans so the UI never blocks on lsof. Failed scans keep old results."""

    def __init__(self, include_external: bool, interval: float = 3.5):
        super().__init__(daemon=True)
        self.include_external = include_external
        self.interval = interval
        self.servers: Optional[List[Server]] = None
        self.snap = Snap()
        self.at = 0.0
        self.gen = 0
        self.wake = threading.Event()

    def run(self):
        while True:
            try:
                servers, snap = scan(self.include_external)
                if snap:
                    self.servers, self.snap, self.at = servers, snap, time.time()
                    self.gen += 1
            except Exception:
                pass
            self.wake.wait(self.interval)
            self.wake.clear()

    def refresh(self, delay: float = 0.0):
        if delay:
            t = threading.Timer(delay, self.wake.set)
            t.daemon = True
            t.start()
        else:
            self.wake.set()


def set_title(title: str) -> None:
    try:
        sys.stdout.write(f"\033]0;{title}\007")
        sys.stdout.flush()
    except OSError:
        pass


def put(win, y: int, x: int, text: str, attr: int = 0) -> None:
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x < 0 or x >= w:
        return
    try:
        win.addnstr(y, x, text, w - x, attr)
    except Exception:  # curses.error on the bottom-right cell etc.
        pass


def cp(n: int) -> int:
    import curses
    try:
        return curses.color_pair(n)
    except Exception:
        return 0


def init_colors():
    import curses
    try:
        curses.start_color()
        curses.use_default_colors()
        for n, c in ((C_GREEN, curses.COLOR_GREEN), (C_YELLOW, curses.COLOR_YELLOW),
                     (C_BLUE, curses.COLOR_BLUE), (C_CYAN, curses.COLOR_CYAN),
                     (C_MAGENTA, curses.COLOR_MAGENTA), (C_RED, curses.COLOR_RED)):
            curses.init_pair(n, c, -1)
    except Exception:
        pass
    try:
        curses.curs_set(0)
    except Exception:
        pass


# Content inset inside the popup border: rows top/bottom, columns left/right.
PAD_Y, PAD_X = 1, 2


def content_area(stdscr):
    """A padded sub-window to draw into. It shares stdscr's cells, so stdscr.erase() and
    stdscr.refresh() still cover it."""
    h, w = stdscr.getmaxyx()
    if h <= 2 * PAD_Y + 4 or w <= 2 * PAD_X + 20:
        return stdscr  # too small to spare the padding
    return stdscr.derwin(h - 2 * PAD_Y, w - 2 * PAD_X, PAD_Y, PAD_X)


def draw_filter_tabs(win, flt: int, counts: Dict[str, int]) -> int:
    """A tab bar on rows 0-1:

         1 useful 8    2 herdr 7    3 orphans 0    4 all 28
        ━━━━━━━━━━━━━━──────────────────────────────────────

    The digit (its shortcut) is cyan; the active tab is bold over a heavy cyan bar, the
    others dim over a thin rule. Returns the x after the last tab."""
    import curses
    w = win.getmaxyx()[1]
    put(win, 1, 0, "─" * w, curses.A_DIM)
    x = 0
    for i, f in enumerate(FILTERS):
        active = i == flt
        label = f"{f} {counts[f]}"
        tab_w = len(label) + 4  # " 1 " + label + " "
        put(win, 0, x + 1, str(i + 1), cp(C_CYAN) | curses.A_BOLD)
        put(win, 0, x + 3, label, curses.A_BOLD if active else curses.A_DIM)
        if active:
            put(win, 1, x, "━" * tab_w, cp(C_CYAN) | curses.A_BOLD)
        x += tab_w + 1
    return x


def draw_footer(win, conf: "Confirm", keys: List[Tuple[str, str]]) -> None:
    """Bottom two rows: a status line (y/N prompt or the last message) above a help line
    of `key description` pairs. The help line is always shown."""
    import curses
    h, w = win.getmaxyx()
    status = conf.status()
    if status:
        put(win, h - 2, 0, status[0], status[1])
    x = 0
    for key, desc in keys:
        if x + len(key) + 1 + len(desc) >= w:
            break
        put(win, h - 1, x, key, cp(C_CYAN) | curses.A_BOLD)
        put(win, h - 1, x + len(key) + 1, desc, curses.A_DIM)
        x += len(key) + 1 + len(desc) + 3


FOOTER_ROWS = 2


class Confirm:
    """y/N prompt living in the footer. Any key other than y cancels."""

    def __init__(self):
        self.prompt = ""
        self.action = None
        self.msg = ""
        self.msg_at = 0.0

    def ask(self, prompt: str, action) -> None:
        self.prompt, self.action = prompt + " y/N", action

    def say(self, msg: str) -> None:
        self.msg, self.msg_at = msg, time.time()

    def handle(self, ch: int) -> bool:
        """True if the key was consumed by a pending prompt."""
        if not self.action:
            return False
        action, self.action, self.prompt = self.action, None, ""
        if ch in (ord("y"), ord("Y")):
            self.say(action() or "done")
        else:
            self.say("cancelled")
        return True

    def status(self) -> Optional[Tuple[str, int]]:
        """The pending prompt or a recent message, for a status line of its own."""
        import curses
        if self.prompt:
            return self.prompt, curses.A_REVERSE | curses.A_BOLD
        if self.msg and time.time() - self.msg_at < 6:
            return self.msg, curses.A_BOLD
        return None

    def footer(self, help_text: str) -> Tuple[str, int]:
        import curses
        if self.prompt:
            return self.prompt, curses.A_REVERSE | curses.A_BOLD
        if self.msg and time.time() - self.msg_at < 6:
            return self.msg, curses.A_BOLD
        return help_text, curses.A_DIM


def kill_refusal(pid: int, cmd: str) -> str:
    if pid <= 1:
        return "refusing to kill pid 1"
    if pid == os.getpid():
        return "refusing to kill myself"
    if is_herdr_server(cmd):
        return "refusing to kill the herdr server"
    if pid in LAST.get("shells", {}):
        return "refusing to kill a pane shell"
    if is_system_cmd(cmd):
        return "refusing to kill a system binary"
    if is_vm_forwarder(cmd):
        # Docker Desktop/OrbStack/colima serve every container: signalling them stops all.
        return "refusing to signal the container runtime (it serves every container)"
    return ""


# ----- process tree

def tree_nodes(pid: int) -> List[dict]:
    procs, shells = LAST["procs"], LAST["shells"]
    ports, snap = LAST["ports"], LAST["snap"]
    nodes: List[dict] = []
    anc: List[int] = []
    cur = procs.get(pid, {}).get("ppid", 0)
    seen = {pid}
    while cur and cur in procs and cur not in seen:
        seen.add(cur)
        anc.append(cur)
        if cur == 1:
            break
        cur = procs[cur]["ppid"]
    anc.reverse()

    def tags(p: int, ancestor: bool) -> List[Tuple[str, int]]:
        out = []
        info = procs.get(p, {})
        if p in shells:
            pane = snap.panes.get(shells[p], {})
            out.append((f"◆ shell of pane {shells[p]} ({pane.get('label', '?')})", 0))
        if is_herdr_server(info.get("cmd", "")):
            out.append(("◆ herdr server", 0))
        if p == 1:
            out.append(("launchd/init: re-parented processes land here", 0))
        envp = (info.get("env") or {}).get("pane")
        if not ancestor and envp and envp not in snap.panes:
            out.append((f"⚠ started in closed pane {envp}", C_YELLOW))
        return out

    def node(p: int, depth: int, kind: str) -> dict:
        info = procs.get(p, {"cmd": "?", "etime": ""})
        return {"pid": p, "depth": min(depth, 20), "kind": kind,
                "name": proc_name(info["cmd"]), "cmd": info["cmd"],
                "uptime": fmt_uptime(info["etime"]), "ports": ports.get(p, []),
                "tags": tags(p, kind == "ancestor")}

    for d, a in enumerate(anc):
        nodes.append(node(a, d, "ancestor"))
    base = len(anc)
    nodes.append(node(pid, base, "self"))
    children: Dict[int, List[int]] = {}
    for p, info in procs.items():
        children.setdefault(info["ppid"], []).append(p)

    def desc(p: int, depth: int):
        for c in sorted(children.get(p, [])):
            if len(nodes) - base > 200 or c == p:
                return
            nodes.append(node(c, depth, "child"))
            desc(c, depth + 1)

    desc(pid, base + 1)
    return nodes


def subtree_pids(pid: int) -> List[int]:
    procs = LAST["procs"]
    children: Dict[int, List[int]] = {}
    for p, info in procs.items():
        children.setdefault(info["ppid"], []).append(p)
    out, stack = [], [pid]
    while stack:
        p = stack.pop()
        if p in out:
            continue
        out.append(p)
        stack.extend(children.get(p, []))
    return out


def tree_view(stdscr, pid: int, title: str) -> None:
    """Modal process tree. Returns to the caller; raises Quit on q."""
    import curses
    nodes = tree_nodes(pid)
    sel = next((i for i, n in enumerate(nodes) if n["kind"] == "self"), 0)
    top = 0
    wrap = False
    conf = Confirm()
    rescan_at = 0.0
    set_title(f"tree {pid}")

    def do_kill(p: int, sig: int, label: str):
        def act():
            nonlocal rescan_at
            rescan_at = time.time() + 0.7
            return signal_pid(p, sig) + label
        return act

    while True:
        if rescan_at and time.time() >= rescan_at:
            rescan_at = 0.0
            scan(True)
            if pid in LAST["procs"]:
                nodes = tree_nodes(pid)
                sel = min(sel, len(nodes) - 1)
            else:
                conf.say(f"server {pid} is gone; showing the old tree")
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        put(stdscr, 0, 0, f"process tree  {title}", curses.A_BOLD)
        body_h = max(1, h - 4)
        lines: List[Tuple[int, int]] = []  # (node index, 0=main / 1=cmd)
        for i, n in enumerate(nodes):
            lines.append((i, 0))
            if wrap or i == sel:
                lines.append((i, 1))
        sel_line = next(k for k, (i, part) in enumerate(lines) if i == sel and part == 0)
        if sel_line < top:
            top = sel_line
        if sel_line + 1 >= top + body_h:
            top = sel_line + 2 - body_h
        top = max(0, top)
        for row, (i, part) in enumerate(lines[top:top + body_h]):
            n = nodes[i]
            y = 1 + row
            x = 1 + n["depth"] * 2
            if part == 1:
                put(stdscr, y, x + 4, n["cmd"], curses.A_DIM)
                continue
            attr = curses.A_DIM if n["kind"] == "ancestor" else 0
            if n["kind"] == "self":
                attr = cp(C_GREEN) | curses.A_BOLD
            if i == sel:
                attr |= curses.A_REVERSE
            mark = "▶ " if n["kind"] == "self" else "  "
            label = f"{mark}{n['name']} ({n['pid']})"
            put(stdscr, y, x, label, attr)
            cx = x + len(label) + 1
            if n["ports"]:
                pl = " ".join(f":{p}" for p in n["ports"])
                put(stdscr, y, cx, pl, cp(C_CYAN))
                cx += len(pl) + 1
            for text, color in n["tags"]:
                put(stdscr, y, cx, text, cp(color) if color else curses.A_DIM)
                cx += len(text) + 2
            up = n["uptime"]
            if w - len(up) - 1 > cx:
                put(stdscr, y, w - len(up) - 1, up, curses.A_DIM)
        cur = nodes[sel]
        put(stdscr, h - 2, 0, f"pid {cur['pid']}  {tilde(LAST['cwds'].get(cur['pid'], ''))}",
            curses.A_DIM)
        text, attr = conf.footer("j/k move  x/X kill  K kill subtree  c copy cmd  w wrap"
                                 "  h back  q quit")
        put(stdscr, h - 1, 0, text, attr)
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == -1:
            continue
        if conf.handle(ch):
            continue
        if ch == ord("q"):
            raise Quit()
        if ch in (ord("h"), ord("t"), 27, curses.KEY_LEFT, curses.KEY_BACKSPACE, 127, 8):
            return
        if ch in (ord("j"), curses.KEY_DOWN):
            sel = min(len(nodes) - 1, sel + 1)
        elif ch in (ord("k"), curses.KEY_UP):
            sel = max(0, sel - 1)
        elif ch == ord("g"):
            sel = 0
        elif ch == ord("G"):
            sel = len(nodes) - 1
        elif ch == ord("w"):
            wrap = not wrap
        elif ch == ord("c"):
            conf.say(copy_text(cur["cmd"]))
        elif ch in (ord("x"), ord("X"), ord("K")):
            why = kill_refusal(cur["pid"], cur["cmd"])
            if why:
                conf.say(why)
            elif ch == ord("K"):
                pids = subtree_pids(cur["pid"])
                bad = [p for p in pids if kill_refusal(p, LAST["procs"].get(p, {})
                                                       .get("cmd", ""))]
                if bad:
                    conf.say(f"subtree contains protected pid {bad[0]}; refusing")
                else:
                    def act(pids=pids):
                        nonlocal rescan_at
                        rescan_at = time.time() + 0.7
                        for p in reversed(pids):
                            signal_pid(p, signal.SIGTERM)
                        return f"sent SIGTERM to {len(pids)} processes"
                    conf.ask(f"SIGTERM {cur['name']} ({cur['pid']}) and its "
                             f"{len(pids) - 1} descendants?", act)
            else:
                sig = signal.SIGKILL if ch == ord("X") else signal.SIGTERM
                conf.ask(f"{signal.Signals(sig).name} {cur['name']} ({cur['pid']})?",
                         do_kill(cur["pid"], sig, ""))


# ----- servers panel

def server_kill_prompt(conf: Confirm, scanner: Scanner, s: Server, hard: bool) -> None:
    why = kill_refusal(s.pid, s.cmd)
    if why:
        if is_vm_forwarder(s.cmd):
            why = "won't stop Docker itself; stop one container from the Ports view " \
                  "(machine action)"
        conf.say(why)
        return
    sig = signal.SIGKILL if hard else signal.SIGTERM

    def act():
        scanner.refresh(0.7)
        return signal_pid(s.pid, sig)
    ports = " ".join(f":{p}" for p in s.ports)
    conf.ask(f"{signal.Signals(sig).name} {s.name} pid {s.pid} ({ports})?", act)


# ----- servers panel table

# (header, attr kind); widths are computed per frame by panel_widths().
PANEL_COLS = (("NAME", "name"), ("PROCESS", "cmd"), ("PORT", "port"), ("PID", "pid"),
              ("SPACE", "space"), ("TAB", "tab"), ("PATH", "path"))


def short_cmd(cmd: str) -> str:
    """The command with absolute paths cut to their basename: `node …/vite --port 5173`."""
    out = []
    for tok in cmd.split():
        if tok.startswith("/") and "/" in tok[1:]:
            tok = "…/" + os.path.basename(tok.rstrip("/"))
        out.append(tok)
    return " ".join(out)


PROC_LEVELS = ("name", "short", "full")
PANEL_GAP = 2  # spaces between columns


def panel_widths(servers: List[Server], w: int, level: str = "short") -> List[int]:
    name_w = max([4] + [len(s.name) for s in servers])
    port_w = max([4] + [len(" ".join(f":{p}" for p in s.ports)) for s in servers])
    pid_w = max([3] + [len(str(s.pid)) for s in servers])
    space_w = max([5] + [len(panel_space(s)) for s in servers])
    tab_w = max([3] + [len(panel_tab(s)) for s in servers])
    name_w, port_w = min(name_w, 14), min(port_w, 18)
    space_w, tab_w = min(space_w, 18), min(tab_w, 24)
    gaps = PANEL_GAP * (6 if level != "name" else 5)  # between each shown column
    fixed = name_w + port_w + pid_w + space_w + tab_w + gaps
    rest = max(20, w - fixed)
    share = {"name": 0, "short": 11, "full": 15}[level]  # twentieths of the free width
    cmd_w = max(12, rest * share // 20) if share else 0
    return [name_w, cmd_w, port_w, pid_w, space_w, tab_w, max(8, rest - cmd_w)]


def panel_detail_lines(s: Server) -> List[Tuple[str, str]]:
    """(text, tone) lines for the expanded row; tone is "dim" or "warn"."""
    lines = [("cmd    " + s.cmd, "dim"),
             ("path   " + (s.cwd or "?"), "dim"),
             ("chain  " + " ← ".join([f"{s.name}({s.pid})"] + s.chain), "dim")]
    info = f"origin {s.origin}: {s.why}" if s.origin else "origin ?"
    info += f"   up {fmt_uptime(s.uptime)}   bind {s.exposure}"
    lines.append((info, "warn" if s.status == "orphan" else "dim"))
    ok, why = useful_verdict(s)
    lines.append((f"useful {'yes' if ok else 'no'} ({why})", "dim"))
    if s.status == "live":
        pane = f"pane   {s.workspace} › {s.tab} › {s.pane or s.pane_id}"
        if s.pane_agent:
            pane += f"  [{s.pane_agent}]"
        if s.spawned_by and s.spawned_by != s.pane_agent:
            pane += f"  spawned by {s.spawned_by}"
        lines.append((pane, "dim"))
    elif s.note:
        lines.append(("note   " + s.note, "warn" if s.status == "orphan" else "dim"))
    if s.containers:
        lines.append(("docker " + ", ".join(s.containers), "dim"))
    return lines


def panel_space(s: Server) -> str:
    if s.status == "live":
        return s.workspace or s.workspace_id or "?"
    if s.status == "orphan":
        return "⚠ " + (s.workspace or s.workspace_id or "orphan")
    return f"({s.origin})" if s.origin else "-"


def panel_tab(s: Server) -> str:
    if s.status == "live":
        return s.tab or s.tab_id or "?"
    return "(pane gone)" if s.status == "orphan" else "-"


def panel_cells(s: Server, widths: List[int], level: str = "short") -> List[Tuple[str, int]]:
    import curses
    orphan = cp(C_YELLOW) if s.status == "orphan" else 0
    return [
        (s.name, curses.A_BOLD),
        (s.cmd if level == "full" else short_cmd(s.cmd), curses.A_DIM),
        (fit_ports(s.ports, widths[2]),
         curses.A_BOLD | (cp(C_RED) if s.exposure == "any" else 0)),
        (str(s.pid), 0),
        (panel_space(s), orphan or (cp(C_GREEN) if s.status == "live" else curses.A_DIM)),
        (panel_tab(s), orphan or (0 if s.status == "live" else curses.A_DIM)),
        (tilde(s.cwd), curses.A_DIM),
    ]


def panel_ui(stdscr) -> None:
    import curses
    init_colors()
    stdscr.timeout(250)
    stdscr.keypad(True)
    set_title("Servers")
    # Always scan everything (the filters need counts for every origin); the filter
    # decides what is shown.
    scanner = Scanner(include_external=True)
    scanner.start()
    conf = Confirm()
    sel = 0
    top = 0
    level, expanded = "short", False
    flt = FILTERS.index("herdr")
    while True:
        everything = scanner.servers or []
        counts = {f: sum(1 for s in everything if panel_match(s, f)) for f in FILTERS}
        servers = [s for s in everything if panel_match(s, FILTERS[flt])]
        sel = max(0, min(sel, len(servers) - 1))
        stdscr.erase()
        win = content_area(stdscr)
        h, w = win.getmaxyx()
        x = draw_filter_tabs(win, flt, counts)
        state = f"process: {level}" + ("  ·  expanded" if expanded else "")
        if scanner.servers is None:
            state = "scanning…  " + state
        put(win, 0, x + 2, state, curses.A_DIM)
        cfg_err = load_config().error
        if cfg_err:
            put(win, 0, x + len(state) + 4, "config error: run `herdr_servers.py config`",
                cp(C_RED))
        widths = panel_widths(servers, w, level)
        shown = [(name, kind, cw) for (name, kind), cw in zip(PANEL_COLS, widths) if cw]
        head_y = 3
        hx = 0
        for name, _, cw in shown:
            put(win, head_y, hx, name, curses.A_BOLD | curses.A_UNDERLINE)
            hx += cw + PANEL_GAP
        # Display lines: each server's row, plus the expanded block under the selection.
        lines: List[Tuple[str, object]] = []
        for i, srv in enumerate(servers):
            lines.append(("row", i))
            if expanded and i == sel:
                lines.extend(("detail", d) for d in panel_detail_lines(srv))
        detail_h = 3 if servers and not expanded else 0  # rule + two lines
        body_y = head_y + 1
        body_h = max(1, h - body_y - FOOTER_ROWS - 1 - detail_h)
        # Keep the selected row and its expanded block on screen; the row wins if both
        # can't fit.
        sel_idx = [k for k, (t, v) in enumerate(lines) if t == "detail" or v == sel]
        if sel_idx:
            first, last = sel_idx[0], sel_idx[-1]
            if first < top:
                top = first
            if last >= top + body_h:
                top = min(first, last - body_h + 1)
        top = max(0, min(top, max(0, len(lines) - body_h)))
        for i, (kind, v) in enumerate(lines[top:top + body_h]):
            y = body_y + i
            if kind == "detail":
                text, tone = v
                put(win, y, 2, text, cp(C_YELLOW) if tone == "warn" else curses.A_DIM)
                continue
            srv = servers[v]
            base = curses.A_REVERSE if v == sel else 0
            if base:
                put(win, y, 0, " " * w, base)
            cx = 0
            cells = [c for c, cw in zip(panel_cells(srv, widths, level), widths) if cw]
            for (text, attr), (_, col, cw) in zip(cells, shown):
                if len(text) > cw:  # paths keep their tail, everything else its head
                    text = "…" + text[-(cw - 1):] if col == "path" else text[:cw]
                put(win, y, cx, text, attr | base)
                cx += cw + PANEL_GAP
        if detail_h:
            srv = servers[sel]
            dy = h - FOOTER_ROWS - 1 - detail_h  # one blank row above the footer
            put(win, dy, 0, "─" * w, curses.A_DIM)
            put(win, dy + 1, 0, srv.cmd, curses.A_DIM)
            put(win, dy + 2, 0, srv.note or srv.why or tilde(srv.cwd),
                cp(C_YELLOW) if srv.status == "orphan" else curses.A_DIM)
        if scanner.servers is not None and not servers:
            put(win, body_y, 0, f"nothing in '{FILTERS[flt]}'  (←/→ other tabs)",
                curses.A_DIM)
        draw_footer(win, conf, [
            ("j/k", "move"), ("←/→", "tabs"), ("⏎", "focus pane"),
            ("d", "cycle process detail"), ("D", "collapse row" if expanded else "expand row"),
            ("t", "process tree"), ("x", "stop"), ("X", "force kill"), ("r", "refresh"),
            ("q", "close")])
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == -1 or conf.handle(ch):
            continue
        cur = servers[sel] if servers else None
        if ch in (ord("q"), 27):
            return
        if ch in (ord("j"), curses.KEY_DOWN):
            sel = min(len(servers) - 1, sel + 1)
        elif ch in (ord("k"), curses.KEY_UP):
            sel = max(0, sel - 1)
        elif ch == ord("d"):
            level = PROC_LEVELS[(PROC_LEVELS.index(level) + 1) % len(PROC_LEVELS)]
        elif ch == ord("D"):
            expanded = not expanded
        elif ch in (curses.KEY_RIGHT, ord("l"), 9, ord("a")):
            flt, sel, top = (flt + 1) % len(FILTERS), 0, 0
        elif ch in (curses.KEY_LEFT, ord("h"), curses.KEY_BTAB, ord("A")):
            flt, sel, top = (flt - 1) % len(FILTERS), 0, 0
        elif ord("1") <= ch <= ord("0") + len(FILTERS):
            flt, sel, top = ch - ord("1"), 0, 0
        elif ch == ord("r"):
            scanner.refresh()
            conf.say("refreshing")
        elif cur is None:
            continue
        elif ch in (10, 13, curses.KEY_ENTER):
            conf.say(focus_server(cur))
        elif ch == ord("t"):
            tree_view(stdscr, cur.pid, f"{cur.name} " +
                      " ".join(f":{p}" for p in cur.ports))
            set_title("Servers")
        elif ch in (ord("x"), ord("X")):
            server_kill_prompt(conf, scanner, cur, ch == ord("X"))


# ----- ports view

FILTERS = ("useful", "herdr", "orphans", "all")


def filter_match(s: "Server", flt: str) -> bool:
    origin = s.origin
    if flt == "useful":
        return useful_verdict(s)[0]
    if flt == "herdr":
        return origin in ("herdr", "orphan")
    if flt == "orphans":
        return origin == "orphan"
    return True


def panel_match(s: "Server", flt: str) -> bool:
    """The Servers panel filters herdr/orphans by where a server runs (its pane), not by
    what it is: a Docker forwarder started from a pane still belongs to that pane."""
    if flt == "herdr":  # an agent's own internal port is not a server it started
        return s.status in ("live", "orphan") and s.origin != "agent"
    if flt == "orphans":
        return s.status == "orphan"
    return filter_match(s, flt)


def port_rows(servers: List[Server], docker: Dict[int, Tuple[str, str]]) -> List[dict]:
    rows = []
    for s in servers:
        for p in s.ports:
            container = docker[p][1] if s.origin == "docker" and p in docker else ""
            rows.append({"s": s, "port": p, "container": container})
    return rows


def row_haystack(r: dict) -> str:
    s = r["s"]
    return " ".join(str(x) for x in (r["port"], s.pid, s.name, s.cmd, s.cwd, s.origin,
                                     s.runtime, s.workspace, s.tab, s.pane,
                                     r["container"])).lower()


def sort_rows(rows: List[dict], mode: str, ws_order: Dict[str, int]) -> List[dict]:
    if mode == "port":
        return sorted(rows, key=lambda r: (r["port"], r["s"].pid))
    return sorted(rows, key=lambda r: (RANK.get(r["s"].origin, 9),
                                       ws_order.get(r["s"].workspace_id, 1 << 30)
                                       if r["s"].workspace_id else 1 << 31,
                                       r["s"].tab_id, r["port"]))


def herdr_cell(s: Server) -> str:
    if s.status == "live":
        return f"{s.workspace} › {s.tab}"
    if s.status == "orphan":
        return f"⚠ {s.workspace or s.workspace_id or '?'} (pane gone)"
    return "-"


def machine_ui(stdscr) -> None:
    import curses
    init_colors()
    stdscr.timeout(250)
    stdscr.keypad(True)
    set_title("Ports")
    scanner = Scanner(include_external=True)
    scanner.start()
    conf = Confirm()
    flt, sort_mode, details = 0, "useful", True
    query, searching = "", False
    sel, top = 0, 0
    cols = (("PORT", 6), ("BIND", 6), ("PID", 7), ("ORIGIN", 7), ("RT", 7), ("PROCESS", 16),
            ("HERDR", 30), ("UP", 6))
    while True:
        servers = scanner.servers or []
        docker = LAST.get("docker", {})
        allrows = port_rows(servers, docker)
        if query:
            q = query.lower()
            allrows = [r for r in allrows if q in row_haystack(r)]
        counts = {f: sum(1 for r in allrows if filter_match(r["s"], f))
                  for f in FILTERS}
        ws_order = {wid: i for i, wid in enumerate(scanner.snap.ws_order)}
        rows = sort_rows([r for r in allrows if filter_match(r["s"], FILTERS[flt])],
                         sort_mode, ws_order)
        sel = max(0, min(sel, len(rows) - 1))
        stdscr.erase()
        win = content_area(stdscr)
        h, w = win.getmaxyx()
        x = draw_filter_tabs(win, flt, counts)
        ago = f"{int(time.time() - scanner.at)}s ago" if scanner.at else "scanning…"
        put(win, 0, x + 2, f"sort: {sort_mode}  ·  {ago}", curses.A_DIM)
        y = 3
        if searching or query:
            put(win, y, 0, f"/{query}" + ("▏" if searching else ""), curses.A_BOLD)
            y += 1
        hx = 0
        for name, cw in cols:
            put(win, y, hx, name, curses.A_BOLD | curses.A_UNDERLINE)
            hx += cw + 1
        put(win, y, hx, "CWD / CONTAINER", curses.A_BOLD | curses.A_UNDERLINE)
        y += 1
        detail_h = 6 if details else 0
        body_h = max(1, h - y - FOOTER_ROWS - detail_h)
        if sel < top:
            top = sel
        if sel >= top + body_h:
            top = sel - body_h + 1
        top = max(0, min(top, max(0, len(rows) - body_h)))
        for i, r in enumerate(rows[top:top + body_h]):
            s = r["s"]
            idx = top + i
            base = curses.A_REVERSE if idx == sel else 0
            cells = [
                (str(r["port"]), curses.A_BOLD),
                ({"local": "local", "any": "ALL", "lan": "lan"}[s.exposure],
                 cp(C_RED) if s.exposure == "any" else curses.A_DIM),
                (str(s.pid), 0),
                (s.origin, cp(ORIGIN_COLOR[s.origin]) if s.origin in ORIGIN_COLOR
                 else curses.A_DIM),
                (s.runtime, curses.A_DIM),
                (s.name, 0),
                (herdr_cell(s), cp(C_YELLOW) if s.status == "orphan" else 0),
                (fmt_uptime(s.uptime), curses.A_DIM),
            ]
            if base:
                put(win, y + i, 0, " " * w, base)
            cx = 0
            for (text, attr), (_, cw) in zip(cells, cols):
                put(win, y + i, cx, text[:cw], attr | base)
                cx += cw + 1
            put(win, y + i, cx, r["container"] or tilde(s.cwd), curses.A_DIM | base)
        if scanner.servers is not None and not rows:
            put(win, y, 2, "nothing matches", curses.A_DIM)
        if details and rows:
            r = rows[sel]
            s = r["s"]
            dy = h - FOOTER_ROWS - detail_h
            put(win, dy, 0, "─" * w, curses.A_DIM)
            put(win, dy + 1, 0, f"http://localhost:{r['port']}", curses.A_BOLD)
            why = f"{s.origin}: {s.why}"
            verdict = useful_verdict(s)[1]
            if verdict.startswith("config"):
                why += f"  [{verdict}]"
            put(win, dy + 1, len(f"http://localhost:{r['port']}") + 2, why,
                cp(ORIGIN_COLOR.get(s.origin, 0)))
            if s.status == "live":
                where = f"where {s.workspace} › {s.tab} › {s.pane} [{s.pane_id}]"
            else:
                where = f"where {s.note or '-'}"
            if s.spawned_by:
                where += f"  [bg {s.spawned_by}]"
            put(win, dy + 2, 0, where)
            put(win, dy + 3, 0, f"cmd   {s.cmd}", curses.A_DIM)
            cwd = f"cwd   {tilde(s.cwd)}"
            if r["container"]:
                cwd += f"   container {r['container']}"
            put(win, dy + 4, 0, cwd, curses.A_DIM)
            put(win, dy + 5, 0, "chain " + " <- ".join(s.chain), curses.A_DIM)
        keys = [("/", "search"), ("←/→", "tabs"), ("⏎", "focus pane"), ("o", "open in browser"),
                ("c", "copy URL"), ("t", "process tree"), ("x", "stop"), ("X", "force kill"),
                ("s", "sort"), ("v", "details"), ("q", "close")]
        if searching:
            keys = [("type", "to filter"), ("⏎", "keep"), ("esc", "clear")]
        draw_footer(win, conf, keys)
        stdscr.refresh()
        ch = stdscr.getch()
        if ch == -1 or conf.handle(ch):
            continue
        if searching:
            if ch == 27:
                query, searching = "", False
            elif ch in (10, 13, curses.KEY_ENTER):
                searching = False
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                query = query[:-1]
            elif 32 <= ch < 127:
                query += chr(ch)
            sel = 0
            continue
        cur = rows[sel] if rows else None
        if ch == ord("q"):
            return
        if ch == 27:
            if query:
                query = ""
                continue
            return
        if ch in (ord("j"), curses.KEY_DOWN):
            sel += 1
        elif ch in (ord("k"), curses.KEY_UP):
            sel -= 1
        elif ch in (ord("g"), curses.KEY_HOME):
            sel = 0
        elif ch in (ord("G"), curses.KEY_END):
            sel = len(rows) - 1
        elif ch in (curses.KEY_NPAGE, 4):
            sel += max(1, body_h // (1 if ch == curses.KEY_NPAGE else 2))
        elif ch in (curses.KEY_PPAGE, 21):
            sel -= max(1, body_h // (1 if ch == curses.KEY_PPAGE else 2))
        elif ch in (ord("l"), curses.KEY_RIGHT, ord("f"), 9):
            flt, sel = (flt + 1) % len(FILTERS), 0
        elif ch in (ord("h"), curses.KEY_LEFT, ord("F"), curses.KEY_BTAB):
            flt, sel = (flt - 1) % len(FILTERS), 0
        elif ord("1") <= ch <= ord("4"):
            flt, sel = ch - ord("1"), 0
        elif ch == ord("/"):
            searching = True
        elif ch == ord("s"):
            sort_mode = "port" if sort_mode == "useful" else "useful"
        elif ch == ord("v"):
            details = not details
        elif ch == ord("r"):
            scanner.refresh()
            conf.say("refreshing")
        elif cur is None:
            continue
        elif ch in (10, 13, curses.KEY_ENTER):
            conf.say(focus_server(cur["s"]))
        elif ch == ord("o"):
            conf.say(open_url(cur["port"]))
        elif ch == ord("c"):
            conf.say(copy_text(f"http://localhost:{cur['port']}"))
        elif ch == ord("t"):
            tree_view(stdscr, cur["s"].pid, f"{cur['s'].name} :{cur['port']}")
            set_title("Ports")
        elif ch in (ord("x"), ord("X")):
            machine_kill(conf, scanner, cur, ch == ord("X"))


def machine_kill(conf: Confirm, scanner: Scanner, row: dict, hard: bool) -> None:
    s = row["s"]
    if s.origin == "system":
        conf.say("refusing to kill a system process")
        return
    if s.origin == "docker":
        entry = LAST.get("docker", {}).get(row["port"])
        if not entry:
            conf.say(f"no container publishes :{row['port']}; not signalling Docker itself")
            return
        name = entry[0]

        def act():
            scanner.refresh(0.7)
            return docker_action(name, hard)
        conf.ask(f"docker {'kill' if hard else 'stop'} {name}?", act)
        return
    why = kill_refusal(s.pid, s.cmd)
    if why:
        conf.say(why)
        return
    sig = signal.SIGKILL if hard else signal.SIGTERM
    others = [p for p in s.ports if p != row["port"]]
    extra = f" (also closes {' '.join(':' + str(p) for p in others)})" if others else ""

    def act():
        scanner.refresh(0.7)
        return signal_pid(s.pid, sig)
    conf.ask(f"{signal.Signals(sig).name} {s.name} pid {s.pid} :{row['port']}{extra}?", act)


def cmd_ui(args) -> int:
    import curses
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(machine_ui if args.machine else panel_ui)
    except (Quit, KeyboardInterrupt):
        pass
    return 0


# --------------------------------------------------------------------------- CLI

def cmd_list(args) -> int:
    servers, snap = scan(args.all)
    if not snap:
        print("no data: lsof or herdr did not answer (is herdr running?)", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps([asdict(s) for s in servers], indent=2))
        return 0
    if not servers:
        print("no servers from herdr panes" + ("" if args.all else " (try --all)"))
        return 0
    group = None
    for s in servers:
        g = f"● {s.workspace or s.workspace_id}" if s.status == "live" else \
            ("⚠ orphans" if s.status == "orphan" else "· external")
        if g != group:
            if group is not None:
                print()
            print(g)
            group = g
        ports = " ".join(f":{p}" for p in s.ports)
        where = f"{s.tab} › {s.pane}" if s.status == "live" else (s.note or s.origin)
        agent = s.spawned_by or s.pane_agent
        tail = f"  [{s.via}{' ' + agent if agent else ''}]" if s.via or agent else ""
        print(f"  {ports:<14} {s.name:<16} {s.pid:>7} {fmt_uptime(s.uptime):>6}  {where}{tail}")
        if s.cwd:
            print(f"  {'':<14} {tilde(s.cwd)}")
    return 0


def cmd_config(args) -> int:
    path = config_path()
    if args.init:
        if os.path.exists(path):
            print(f"{path} already exists", file=sys.stderr)
            return 1
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(CONFIG_TEMPLATE)
        print(f"wrote {path}")
        return 0
    cfg = load_config()
    print(f"config   {path}" + ("" if cfg.exists else "  (not found: defaults; --init writes one)"))
    if cfg.error:
        print(f"error    {cfg.error}")
    print(f"origins  {' '.join(cfg.origins)}")
    for key in ("always", "never"):
        items = sorted(getattr(cfg, f"{key}_names")) + \
            [str(p) for p in sorted(getattr(cfg, f"{key}_ports"))]
        print(f"{key:<8} {' '.join(items) or '-'}")
    return 1 if cfg.error else 0


def find_view_pane(title: str) -> Optional[str]:
    data = herdr("pane", "list")
    panes = []

    def collect(o):
        if isinstance(o, dict):
            if ("id" in o or "pane_id" in o) and any(k in o for k in (
                    "label", "title", "terminal_title", "terminal_title_stripped")):
                panes.append(o)
            for v in o.values():
                collect(v)
        elif isinstance(o, list):
            for v in o:
                collect(v)

    collect(data)
    for p in panes:
        for k in ("label", "title", "terminal_title", "terminal_title_stripped"):
            if isinstance(p.get(k), str) and p[k].strip() == title:
                return str(p.get("id") or p.get("pane_id"))
    return None


def cmd_open(args) -> int:
    cmd_ensure()
    title = "Ports" if args.entrypoint == "machine" else "Servers"
    existing = find_view_pane(title)
    if existing and herdr_quiet("plugin", "pane", "focus", existing):
        return 0
    cmd = ["plugin", "pane", "open", "--plugin", plugin_id(), "--entrypoint", args.entrypoint,
           "--placement", args.placement]
    if args.placement == "split":
        cmd += ["--direction", args.direction]
    if args.placement == "popup":
        cmd += ["--width", args.width, "--height", args.height]
    cmd.append("--focus")
    return 0 if herdr_quiet(*cmd) else 1


def cmd_kill(args) -> int:
    servers, snap = scan(True)
    if not snap:
        print("no data: lsof or herdr did not answer", file=sys.stderr)
        return 1
    target = args.target.lstrip(":")
    if not target.isdigit():
        print(f"not a port or pid: {args.target}", file=sys.stderr)
        return 1
    n = int(target)
    match = next((s for s in servers if n in s.ports), None) or \
        next((s for s in servers if s.pid == n), None)
    if not match:
        print(f"nothing listening on :{n} and no server with pid {n}", file=sys.stderr)
        return 1
    why = kill_refusal(match.pid, match.cmd)
    if why:
        print(why, file=sys.stderr)
        container = LAST.get("docker", {}).get(n)
        if is_vm_forwarder(match.cmd) and container:
            print(f"to stop just :{n}, run: docker stop {container[0]}", file=sys.stderr)
        return 1
    print(signal_pid(match.pid, signal.SIGKILL if args.hard else signal.SIGTERM),
          f"({match.name} {' '.join(':' + str(p) for p in match.ports)})")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="herdr_servers.py", description=__doc__.splitlines()[0])
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="sub")
    p = sub.add_parser("list", help="print servers")
    p.add_argument("--json", action="store_true")
    p.add_argument("--all", action="store_true", help="include external listeners")
    p = sub.add_parser("ui", help="interactive view")
    p.add_argument("--machine", action="store_true", help="ports view")
    p = sub.add_parser("watch", help="publish sidebar tokens")
    p.add_argument("--daemon", action="store_true")
    sub.add_parser("ensure", help="start the watcher if it is not running")
    sub.add_parser("stop", help="stop the watcher")
    p = sub.add_parser("open", help="open or focus a view")
    p.add_argument("--placement", default="split",
                   choices=["split", "popup", "overlay", "tab", "zoomed"])
    p.add_argument("--direction", default="right", choices=["right", "down"])
    p.add_argument("--entrypoint", default="panel", choices=["panel", "machine"])
    p.add_argument("--width", default="94%")
    p.add_argument("--height", default="85%")
    p = sub.add_parser("config", help="show the config, or write a starter one")
    p.add_argument("--init", action="store_true", help="write a commented config.toml")
    p = sub.add_parser("kill", help="kill by port or pid")
    p.add_argument("target")
    p.add_argument("-9", dest="hard", action="store_true", help="SIGKILL")
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0].startswith("-") and argv[0] not in ("-h", "--help", "--version")):
        argv.insert(0, "list")  # `list` is the default subcommand
    args = ap.parse_args(argv)
    handlers = {"list": cmd_list, "ui": cmd_ui, "watch": cmd_watch, "ensure": cmd_ensure,
                "stop": cmd_stop, "open": cmd_open, "kill": cmd_kill,
                "config": cmd_config}
    return handlers[args.sub](args)


if __name__ == "__main__":
    sys.exit(main())
