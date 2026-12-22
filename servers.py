"""
Several Plex servers in one config. Each server is a separate run of the script
with its own reports and logs, so nothing is shared between them.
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


def select_server(plex_cfg, name):
    """Make one server the active one. What it leaves out comes from the PLEX section."""
    server = next(s for s in plex_cfg["SERVERS"] if s["NAME"] == name)
    for key in ("SERVER_URL", "AUTH_TOKEN", "LIBRARIES"):
        plex_cfg[key] = server.get(key) or plex_cfg[key]


def run_servers(names, parallel, lock=None):
    """Run the script once per server. Returns the highest exit code."""
    # Children share the lock, so it stays held until the last of them ends
    options = {"pass_fds": [lock.fileno()]} if lock else {}
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    children, readers, stopped = {}, [], False

    def start(name, **kwargs):
        command = [sys.executable, os.path.realpath(sys.argv[0]), *sys.argv[1:], "--server", name, "--child"]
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
