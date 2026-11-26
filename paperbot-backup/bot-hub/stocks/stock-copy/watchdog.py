"""systemd watchdog pings (stdlib only). No-op when not run under systemd."""
import os
import socket


def _notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


def ready():
    _notify("READY=1")


def alive():
    """Call regularly from any long-running loop; systemd restarts us if these stop."""
    _notify("WATCHDOG=1")
