"""Reversible Unix Socket takeover with ownership checks and a shared lock."""

import argparse
import errno
import fcntl
import json
import os
import socket
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path


def identity(path):
    st = path.stat()
    if not stat.S_ISSOCK(st.st_mode):
        raise RuntimeError("Expected a Unix socket")
    return [st.st_dev, st.st_ino]


def _lstat_identity(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISSOCK(st.st_mode):
        return None
    return [st.st_dev, st.st_ino]


def socket_status(path, timeout=0.5):
    """Classify a path without modifying it: absent, symlink, non_socket, live, stale, unknown."""
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return "absent"
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not stat.S_ISSOCK(st.st_mode):
        return "non_socket"
    before = [st.st_dev, st.st_ino]
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(timeout)
        sock.connect(str(path))
        return "live"
    except OSError as exc:
        if exc.errno == errno.ECONNREFUSED and _lstat_identity(path) == before:
            return "stale"
        return "unknown"
    finally:
        sock.close()


def _write_state(state, data):
    state.parent.mkdir(parents=True, exist_ok=True)
    temp = state.with_name("." + state.name + "." + uuid.uuid4().hex)
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(state)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def locked(public):
    with (public.parent / ("." + public.name + ".fnmusic.lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_state(state, public, backup, proxy):
    data = json.loads(state.read_text())
    if [data.get(k) for k in ("public", "backup", "proxy")] != [
        str(x.absolute()) for x in (public, backup, proxy)
    ]:
        raise RuntimeError("Takeover belongs to another deployment")
    return data


def owned_link(public, proxy):
    return public.is_symlink() and os.readlink(public) == str(proxy.absolute())


def is_taken_over(public, backup, proxy, state):
    """Lightweight read-only check using lstat/readlink only (no socket connects)."""
    public, backup, proxy, state = map(Path, (public, backup, proxy, state))
    if not state.exists():
        return False
    try:
        data = read_state(state, public, backup, proxy)
    except (OSError, ValueError, RuntimeError):
        return False
    if not owned_link(public, proxy):
        return False
    if _lstat_identity(backup) != data.get("original"):
        return False
    if _lstat_identity(proxy) != data.get("proxy_identity"):
        return False
    return True


def official_ready(public, backup, proxy, state):
    """Return True if an active official Music socket is reachable at public or backup."""
    public, backup, proxy, state = map(Path, (public, backup, proxy, state))
    if socket_status(public) == "live":
        return True
    if state.exists():
        try:
            data = read_state(state, public, backup, proxy)
        except (OSError, ValueError, RuntimeError):
            return False
        if (
            _lstat_identity(backup) == data.get("original")
            and socket_status(backup) == "live"
        ):
            return True
    return False


def take_over(public, backup, proxy, state):
    public, backup, proxy, state = map(Path, (public, backup, proxy, state))
    if len({str(p.absolute()) for p in (public, backup, proxy, state)}) != 4:
        raise RuntimeError("Paths must differ")
    with locked(public):
        proxy_id = identity(proxy)
        if state.exists():
            data = read_state(state, public, backup, proxy)
            backup_matches = _lstat_identity(backup) == data["original"]
            if owned_link(public, proxy) and backup_matches:
                if proxy_id == data["proxy_identity"]:
                    return
                # Proxy restarted and recreated its listener while official stayed intact.
                data["proxy_identity"] = proxy_id
                _write_state(state, data)
                return
            # Official Music updated/restarted (or host rebooted clearing /var/run):
            # public is a live official socket, while backup is either absent or
            # our previously recorded stale socket.
            backup_clearable = (not backup.exists() and not backup.is_symlink()) or (
                backup_matches and socket_status(backup) == "stale"
            )
            if (
                socket_status(public) == "live"
                and _lstat_identity(public) != proxy_id
                and backup_clearable
            ):
                if backup.exists():
                    backup.unlink()
                state.unlink()
            else:
                raise RuntimeError(
                    "Incomplete or changed takeover; restore and inspect before retrying"
                )
        if public.is_symlink() or backup.exists() or backup.is_symlink():
            raise RuntimeError("Socket already managed or backup occupied")
        original = identity(public)
        data = {
            "public": str(public.absolute()),
            "backup": str(backup.absolute()),
            "proxy": str(proxy.absolute()),
            "original": original,
            "proxy_identity": proxy_id,
        }
        _write_state(state, data)
        try:
            public.rename(backup)
            public.symlink_to(proxy.absolute())
        except BaseException:
            if not public.exists() and not public.is_symlink() and backup.exists():
                backup.rename(public)
            if (
                public.exists()
                and not public.is_symlink()
                and identity(public) == original
            ):
                state.unlink(missing_ok=True)
            raise


def restore(public, backup, proxy, state):
    public, backup, proxy, state = map(Path, (public, backup, proxy, state))
    with locked(public):
        if not state.exists():
            if public.is_symlink() or backup.exists():
                raise RuntimeError("No ownership journal; preserving sockets")
            identity(public)
            return
        data = read_state(state, public, backup, proxy)
        if not backup.exists():
            if (
                public.exists()
                and not public.is_symlink()
                and (
                    identity(public) == data["original"]
                    or socket_status(public) == "live"
                )
            ):
                state.unlink()
                return
            if owned_link(public, proxy):
                public.unlink()
                state.unlink()
                return
            raise RuntimeError("Original socket missing; preserving current endpoint")
        if identity(backup) != data["original"]:
            raise RuntimeError("Original socket changed")
        if public.exists() or public.is_symlink():
            if not owned_link(public, proxy):
                if (
                    socket_status(public) == "live"
                    and socket_status(backup) == "stale"
                ):
                    # Official Music already restarted/updated on public; clean up our stale backup.
                    backup.unlink()
                    state.unlink()
                    return
                raise RuntimeError("Official endpoint changed; preserving both sockets")
            public.unlink()
        backup.rename(public)
        state.unlink()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["enable", "restore"])
    p.add_argument("--public", default="/var/run/trim_music.socket")
    p.add_argument("--backup", default="/var/run/trim_music.original.socket")
    p.add_argument("--proxy", default="/var/run/fnmusic-lx.socket")
    p.add_argument("--state", default="data/takeover.json")
    args = p.parse_args()
    if args.action == "enable":
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(3)
            conn.connect(args.proxy)
            conn.sendall(b"GET /_ext/healthz HTTP/1.0\r\nHost: localhost\r\n\r\n")
            if b"200 OK" not in conn.recv(4096):
                raise RuntimeError("Proxy health check failed")
    fn = take_over if args.action == "enable" else restore
    fn(args.public, args.backup, args.proxy, args.state)
    print("Socket operation complete")


if __name__ == "__main__":
    main()
