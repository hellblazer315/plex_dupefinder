"""
Several Plex servers in one config. Independent servers are separate runs of the script, with
their own reports and logs. Servers with the same SERVER_GROUP are handled together in one run.
"""
import os
import re
import subprocess
import sys
import threading

NAME = re.compile(r"[A-Za-z0-9][\w.-]*")  # used in file names


def server_names(plex_cfg):
    """Names under PLEX > SERVERS, or [] for a normal single-server config."""
    names = [str(s.get("NAME", "")) for s in plex_cfg["SERVERS"]]
    for name, server in zip(names, plex_cfg["SERVERS"]):
        if not NAME.fullmatch(name):
            raise ValueError("every server needs a NAME of letters, digits, '.', '_' or '-' (got %r)" % name)
        if not server.get("SERVER_URL"):
            raise ValueError("server %r has no SERVER_URL" % name)
    if len({n.lower() for n in names}) != len(names):
        raise ValueError("two servers have the same NAME")
    return names


def server_runs(plex_cfg, together=True):
    """
    What one run covers: {run name: [server names]}. A group is one run, any other server its own.
    With together=False every server is on its own.
    """
    names, runs = server_names(plex_cfg), {}
    for name, server in zip(names, plex_cfg["SERVERS"]):
        group = str(server.get("SERVER_GROUP") or "") if together else ""
        if group and not NAME.fullmatch(group):
            raise ValueError("SERVER_GROUP can only have letters, digits, '.', '_' or '-' (got %r)" % group)
        if group.lower() in {n.lower() for n in names}:
            raise ValueError("%r is both a server and a SERVER_GROUP" % group)
        runs.setdefault(group or name, []).append(name)
    if len({r.lower() for r in runs}) != len(runs):
        raise ValueError("two SERVER_GROUP names differ only in upper and lower case")
    for run, members in runs.items():
        if run not in names and len(members) == 1:
            raise ValueError("only one server has SERVER_GROUP %r" % run)
    return runs


class Server:
    """One Plex server. What its entry in SERVERS leaves out comes from the PLEX section."""

    def __init__(self, plex_cfg, name=None):
        own = next((s for s in plex_cfg["SERVERS"] if s["NAME"] == name), {}) if name else {}
        self.name = name
        self.url, self.token, self.libraries = (
            own.get(key) or plex_cfg[key] for key in ("SERVER_URL", "AUTH_TOKEN", "LIBRARIES"))
        self.plex = None  # the connection
        self.series = {}  # series key -> {'tvdb': id, ...}
        self.roots = []  # library folders


def run_servers(names, parallel, lock=None):
    """Run the script once per name from server_runs. Returns the highest exit code."""
    # Children share the lock, so it stays held until the last of them ends
    options = {"pass_fds": [lock.fileno()]} if lock else {}
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    children, readers, stopped = {}, [], False

    def start(name, **kwargs):
        command = [sys.executable, os.path.realpath(sys.argv[0]), *sys.argv[1:], "--child", name]
        children[name] = subprocess.Popen(command, env=env, **options, **kwargs)
        return children[name]

    def show(name, stream):
        for line in stream:
            print("[%s] %s" % (name, line.rstrip("\n")), flush=True)

    def wait(child):
        """Ctrl+C reaches the child too: let it finish its report. Returns True if interrupted."""
        try:
            child.wait()
            return False
        except KeyboardInterrupt:
            child.wait()
            return True

    if parallel:
        for name in names:
            child = start(name, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          encoding="utf-8", errors="replace")
            readers.append(threading.Thread(target=show, args=(name, child.stdout)))
            readers[-1].start()
        for child in children.values():
            wait(child)
        for reader in readers:
            reader.join()
    else:
        for name in names:
            if stopped:
                break
            print("\n===== %s =====" % name, flush=True)
            stopped = wait(start(name))

    print()
    for name in names:
        code = children[name].returncode if name in children else None
        print("%s: %s" % (name, "not started" if code is None else "finished" if code == 0 else "FAILED (exit code %d)" % code))
    codes = [abs(c.returncode) for c in children.values()]
    return max(codes + [1] if stopped else codes)
