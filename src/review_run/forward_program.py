"""Runs INSIDE the install phase's sandbox (design D-55): a loopback TCP listener that forwards
every connection to the proxy's unix socket, then ``exec`` of the install command.

    python3 -I -S forward_program.py <port> <unix socket path> -- <command> [args...]

It is review-run's own program, started by the same ``bwrap`` call as the command, but it shares
the command's user, pid and network namespaces, so it is NOT a trust boundary: the command can
connect to it (intended), kill it or rewrite its memory (the install then fails with no network),
and can connect to the unix socket itself. What the forwarder can do is exactly what the command
can already do, so all policy lives in the proxy on the other side of the socket. It holds no
secret and has no capability beyond the one socket path.

Standard library only; written for Python 3.8 and later because it runs the host's own
``/usr/bin/python3``. The module is read as text by ``netgateway`` and never imported by review-run.
"""

import os
import socket
import sys
import threading

EXIT_NO_LISTENER = 97
EXIT_USAGE = 98


def pump(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def serve_one(conn, path):
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.connect(path)
    except OSError:
        conn.close()
        upstream.close()
        return
    back = threading.Thread(target=pump, args=(upstream, conn), daemon=True)
    back.start()
    pump(conn, upstream)
    back.join(5.0)
    conn.close()
    upstream.close()


def serve(listener, path):
    while True:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=serve_one, args=(conn, path), daemon=True).start()


def main(argv):
    if len(argv) < 5 or argv[3] != "--" or not argv[1].isdigit():
        os.write(2, b"forward_program: usage\n")
        return EXIT_USAGE
    port, path, command = int(argv[1]), argv[2], argv[4:]
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(64)
    except OSError:
        os.write(2, b"forward_program: no listener\n")
        return EXIT_NO_LISTENER
    if os.fork() == 0:
        # the forwarder: silent, no stdin, never returns
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        try:
            serve(listener, path)
        finally:
            os._exit(0)
    listener.close()
    try:
        os.execvp(command[0], command)
    except OSError:
        os.write(2, b"forward_program: cannot run the command\n")
        return 127


if __name__ == "__main__":
    sys.exit(main(sys.argv))
