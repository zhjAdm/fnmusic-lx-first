import socket
import tempfile
from pathlib import Path

import pytest

from scripts.socket_control import is_taken_over, official_ready, restore, take_over


@pytest.fixture
def tmp_path():
    with tempfile.TemporaryDirectory(prefix="fnlx-", dir="/tmp") as folder:
        yield Path(folder)


def listener(path):
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    s.listen()
    return s


def test_socket_takeover_restore_and_idempotence(tmp_path):
    public = tmp_path / "official.sock"
    backup = tmp_path / "original.sock"
    proxy = tmp_path / "proxy.sock"
    state = tmp_path / "state.json"
    a = listener(public)
    b = listener(proxy)
    try:
        inode = public.stat().st_ino
        take_over(public, backup, proxy, state)
        assert public.is_symlink() and public.resolve() == proxy.resolve()
        assert backup.stat().st_ino == inode
        take_over(public, backup, proxy, state)
        restore(public, backup, proxy, state)
        assert not public.is_symlink() and public.stat().st_ino == inode
        restore(public, backup, proxy, state)
    finally:
        a.close()
        b.close()


def test_unknown_socket_never_overwritten(tmp_path):
    public = tmp_path / "o.sock"
    backup = tmp_path / "b.sock"
    proxy = tmp_path / "p.sock"
    state = tmp_path / "s.json"
    a = listener(public)
    b = listener(proxy)
    c = listener(backup)
    try:
        with pytest.raises(RuntimeError):
            take_over(public, backup, proxy, state)
        assert not public.is_symlink()
    finally:
        a.close()
        b.close()
        c.close()


def test_official_restart_does_not_destroy_new_socket(tmp_path):
    public = tmp_path / "o.sock"
    backup = tmp_path / "b.sock"
    proxy = tmp_path / "p.sock"
    state = tmp_path / "s.json"
    a = listener(public)
    b = listener(proxy)
    try:
        take_over(public, backup, proxy, state)
        public.unlink()
        c = listener(public)
        try:
            inode = public.stat().st_ino
            with pytest.raises(RuntimeError):
                restore(public, backup, proxy, state)
            assert public.stat().st_ino == inode and backup.exists()
        finally:
            c.close()
    finally:
        a.close()
        b.close()


def test_official_update_stale_backup_allows_clean_restore_and_retakeover(tmp_path):
    public = tmp_path / "o.sock"
    backup = tmp_path / "b.sock"
    proxy = tmp_path / "p.sock"
    state = tmp_path / "s.json"
    old_official = listener(public)
    proxy_sock = listener(proxy)
    new_official = None
    try:
        take_over(public, backup, proxy, state)
        assert is_taken_over(public, backup, proxy, state)
        assert official_ready(public, backup, proxy, state)

        # Simulate official Music update: old daemon exits (backup becomes stale),
        # new daemon unlinks symlink and binds a fresh public socket.
        old_official.close()
        public.unlink()
        assert not is_taken_over(public, backup, proxy, state)
        assert not official_ready(public, backup, proxy, state)

        new_official = listener(public)
        new_inode = public.stat().st_ino
        assert not is_taken_over(public, backup, proxy, state)
        assert official_ready(public, backup, proxy, state)

        # restore() cleans up stale backup & journal without touching new official socket.
        restore(public, backup, proxy, state)
        assert not public.is_symlink() and public.stat().st_ino == new_inode
        assert not backup.exists() and not state.exists()

        # Re-takeover succeeds cleanly on the updated official socket.
        take_over(public, backup, proxy, state)
        assert is_taken_over(public, backup, proxy, state)
        assert backup.stat().st_ino == new_inode
    finally:
        old_official.close()
        proxy_sock.close()
        if new_official:
            new_official.close()


def test_take_over_recovers_directly_after_official_update_or_reboot(tmp_path):
    public = tmp_path / "o.sock"
    backup = tmp_path / "b.sock"
    proxy = tmp_path / "p.sock"
    state = tmp_path / "s.json"
    old_official = listener(public)
    proxy_sock = listener(proxy)
    new_official = None
    reboot_official = None
    try:
        take_over(public, backup, proxy, state)
        # Official updates in place while stale backup and state remain.
        old_official.close()
        public.unlink()
        new_official = listener(public)
        new_inode = public.stat().st_ino

        take_over(public, backup, proxy, state)
        assert is_taken_over(public, backup, proxy, state)
        assert backup.stat().st_ino == new_inode

        # Host reboot clears /var/run (backup and symlink gone), leaving only state.json.
        new_official.close()
        public.unlink()
        backup.unlink()
        reboot_official = listener(public)
        reboot_inode = public.stat().st_ino

        take_over(public, backup, proxy, state)
        assert is_taken_over(public, backup, proxy, state)
        assert backup.stat().st_ino == reboot_inode
    finally:
        old_official.close()
        proxy_sock.close()
        if new_official:
            new_official.close()
        if reboot_official:
            reboot_official.close()
