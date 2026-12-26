"""Self-check for the mirror logic. Run: python test_backup.py"""

import os
import queue
import shutil
import stat
import tempfile
import threading
import time
from types import SimpleNamespace

import backup_program
from backup_program import BackupWorker


def write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.chmod(path, stat.S_IWRITE)
    with open(path, "w") as fh:
        fh.write(text)
    if mtime:
        os.utime(path, (mtime, mtime))


def snap(root):
    """Every folder and file under root, with real upper/lower case, and file contents."""
    out = {}
    for here, dirs, files in os.walk(root):
        rel = os.path.relpath(here, root)
        for d in dirs:
            out[os.path.normpath(os.path.join(rel, d))] = None
        for f in files:
            with open(os.path.join(here, f)) as fh:
                out[os.path.normpath(os.path.join(rel, f))] = fh.read()
    return out


def run(*jobs):
    w = BackupWorker([list(j) for j in jobs], queue.Queue(), threading.Event())
    w.run()
    return w


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    src, usb, net = (os.path.join(tmp, n) for n in ("src", "usb", "net"))
    write(os.path.join(src, "a.txt"), "1")
    write(os.path.join(src, "sub", "b.txt"), "2")
    os.makedirs(os.path.join(src, "empty"))
    write(os.path.join(src, "Photo.JPG"), "3")
    write(os.path.join(src, "locked.txt"), "4")
    os.chmod(os.path.join(src, "locked.txt"), stat.S_IREAD)
    write(os.path.join(usb, "stale.txt"), "old")
    write(os.path.join(usb, "olddir", "x.txt"), "old")
    os.chmod(os.path.join(usb, "olddir", "x.txt"), stat.S_IREAD)

    # Desktop -> USB -> network. Stale files already on the USB get removed.
    w = run((src, usb), (usb, net))
    assert not w.errors, w.errors
    assert snap(usb) == snap(src) == snap(net), (snap(src), snap(usb), snap(net))

    # Same-size edit with an older timestamp, folder replaced by a file, case-only
    # rename, empty folder removed, new nested file, read-only file edited.
    write(os.path.join(src, "a.txt"), "9", mtime=time.time() - 3600)
    os.remove(os.path.join(src, "sub", "b.txt"))
    os.rmdir(os.path.join(src, "sub"))
    write(os.path.join(src, "sub"), "now a file")
    os.rename(os.path.join(src, "Photo.JPG"), os.path.join(src, "photo.jpg"))
    os.rmdir(os.path.join(src, "empty"))
    write(os.path.join(src, "new", "deep", "c.txt"), "5")
    write(os.path.join(src, "locked.txt"), "44")
    os.chmod(os.path.join(src, "locked.txt"), stat.S_IREAD)

    w = run((src, usb), (usb, net))
    assert not w.errors, w.errors
    assert snap(usb) == snap(src) == snap(net), (snap(src), snap(usb), snap(net))

    # Nothing changed: nothing copied, deleted, or re-created (slow on big exFAT drives).
    made, real_makedirs = [], os.makedirs
    os.makedirs = lambda *a, **k: made.append(a[0]) or real_makedirs(*a, **k)
    w = run((src, usb))
    os.makedirs = real_makedirs
    assert (w.files_copied, w.files_deleted, w.errors) == (0, 0, []), (w.files_copied, w.files_deleted, w.errors)
    assert len(made) <= 1, made     # only the backup folder itself

    # A source that comes up empty (drive not mounted properly) must not wipe the backup.
    blank = os.path.join(tmp, "blank")
    os.makedirs(blank)
    before = snap(usb)
    w = run((blank, usb))
    assert w.errors and snap(usb) == before

    # A missing source must not touch the backup either.
    w = run((os.path.join(tmp, "missing"), usb))
    assert w.errors and snap(usb) == before

    # Backing up into a folder inside the source is refused.
    w = run((src, os.path.join(src, "inner")))
    assert w.errors and not os.path.exists(os.path.join(src, "inner"))

    # Free space is counted in whole blocks: 5 tiny files need 5 MB on a drive with
    # 1 MB blocks. Replacing files that are already there needs no extra space.
    assert os.name != "nt" or backup_program.block_size(tmp) >= 512
    real_block, real_usage = backup_program.block_size, shutil.disk_usage
    backup_program.block_size = lambda path: 1024 ** 2
    tiny, full = os.path.join(tmp, "tiny"), os.path.join(tmp, "full")
    for free_mb, text, warns in ((4, "new", True), (0, "edited", False)):
        shutil.disk_usage = lambda path: SimpleNamespace(free=free_mb * 1024 ** 2)
        for i in range(5):
            write(os.path.join(tiny, f"{i}.txt"), text)
        w = run((tiny, full))
        assert w.files_copied == 5 and snap(full) == snap(tiny)
        assert any("5.0 MB needed" in e for e in w.errors) == warns, w.errors
        assert len(w.errors) == warns, w.errors
    backup_program.block_size, shutil.disk_usage = real_block, real_usage

print("all mirror checks passed")
