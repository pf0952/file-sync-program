"""
Backup Program

Mirrors folders to backup locations: local folders, USB drives or network
drives. Runs a list of backups in order, e.g. Desktop to USB, then USB to a
network drive. Each destination ends up an exact copy of its source: new and
changed files are copied, and anything deleted from the source is deleted
from the backup.

Backups can run on a schedule through Windows Task Scheduler, which starts
this program with --auto.

Build:
    pip install pyinstaller
    pyinstaller --onefile --windowed --name BackupProgram backup_program.py
"""

import datetime
import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from xml.sax.saxutils import escape

APP_NAME = "Backup Program"
VERSION = "2.0.1"
TASK_NAME = APP_NAME

DEFAULT_SOURCE = "Z:\\"
SETTINGS_NAME = "backup_settings.json"
LOG_NAME = "backup_log.txt"

CHUNK = 1024 * 1024
TIME_SLOP = 2.0         # FAT timestamps are only accurate to 2 seconds
ERROR_LIMIT = 25
RETRIES = 2
LOG_LIMIT = 5 * 1024 * 1024
SKIP_DIRS = {"$recycle.bin", "system volume information"}   # Windows drive-root folders

SCHEDULES = ["Off", "Every few hours", "Daily", "Weekly"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def winpath(path):
    r"""Add the \\?\ prefix so paths longer than 260 characters still work."""
    if os.name != "nt":
        return path
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC" + p[1:]
    return "\\\\?\\" + p


def nice_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def block_size(path):
    """The least space a file takes on this drive. Up to 1 MB or more on exFAT.
    Returns 1 if Windows won't say, so sizes are then counted as they are."""
    try:
        import ctypes
        root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
        sectors, sector_size, free, clusters = (ctypes.c_ulong() for _ in range(4))
        ok = ctypes.windll.kernel32.GetDiskFreeSpaceW(
            ctypes.c_wchar_p(root), ctypes.byref(sectors), ctypes.byref(sector_size),
            ctypes.byref(free), ctypes.byref(clusters))
    except (ImportError, AttributeError):
        return 1
    return (sectors.value * sector_size.value if ok else 0) or 1


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def app_file(name):
    return os.path.join(app_dir(), name)


def load_settings():
    try:
        with open(app_file(SETTINGS_NAME), "r", encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    if "jobs" not in saved and saved.get("dest"):     # settings from version 1
        saved["jobs"] = [[saved.pop("source", DEFAULT_SOURCE), saved.pop("dest")]]
    return saved


def save_settings(**changes):
    # Merge, so a scheduled run and an open window don't wipe each other's keys.
    saved = load_settings()
    saved.update(changes)
    try:
        with open(app_file(SETTINGS_NAME), "w", encoding="utf-8") as fh:
            json.dump(saved, fh, indent=2)
    except OSError:
        pass


def overlap(a, b):
    """True if a and b are the same folder or one is inside the other."""
    a = os.path.normcase(os.path.abspath(a)).rstrip("\\/") + os.sep
    b = os.path.normcase(os.path.abspath(b)).rstrip("\\/") + os.sep
    return a.startswith(b) or b.startswith(a)


def force_remove(func, path, _exc=None):
    """Clear the read-only flag and try again. Also an rmtree error handler."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def take_lock():
    """Keeps a scheduled backup and a manual one from running at the same time.
    Returns a file descriptor to close when done, or None if another backup is running."""
    # In the temp folder, not next to the app: the app may live inside a folder being backed up.
    fd = os.open(os.path.join(tempfile.gettempdir(), "BackupProgram.lock"), os.O_RDWR | os.O_CREAT)
    try:
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except ImportError:
        pass
    except OSError:
        os.close(fd)
        return None
    return fd


def describe_schedule(s):
    mode = s.get("mode", "Off")
    if mode == "Every few hours":
        when = f"every {s.get('hours')} hours"
    elif mode == "Daily":
        when = f"every day at {s.get('at')}"
    elif mode == "Weekly":
        when = f"every {s.get('day')} at {s.get('at')}"
    else:
        return "Not scheduled."
    return f"Runs {when}, even when this window is closed."


def set_schedule(mode, hours, at, day):
    """Creates, replaces or removes the Windows scheduled task.
    Returns an error message, or None if it worked."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if mode == "Off":
            subprocess.run(["schtasks", "/delete", "/tn", TASK_NAME, "/f"],
                           capture_output=True, creationflags=flags)
            return None

        now = datetime.datetime.now().replace(second=0, microsecond=0)
        if mode == "Every few hours":
            start = now + datetime.timedelta(hours=hours)
            trigger = (f"<TimeTrigger><Repetition><Interval>PT{hours}H</Interval></Repetition>"
                       f"<StartBoundary>{start.isoformat()}</StartBoundary></TimeTrigger>")
        else:
            start = now.replace(hour=at[0], minute=at[1])
            if start <= now:
                start += datetime.timedelta(days=1)
            if mode == "Daily":
                by = "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>"
            else:
                by = (f"<ScheduleByWeek><DaysOfWeek><{day}/></DaysOfWeek>"
                      "<WeeksInterval>1</WeeksInterval></ScheduleByWeek>")
            trigger = (f"<CalendarTrigger><StartBoundary>{start.isoformat()}</StartBoundary>"
                       f"{by}</CalendarTrigger>")

        if getattr(sys, "frozen", False):
            command, args = sys.executable, "--auto"
        else:
            pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
            command = pythonw if os.path.exists(pythonw) else sys.executable
            args = f'"{os.path.abspath(__file__)}" --auto'

        # XML instead of plain schtasks flags: it's the only way to set "run as soon
        # as possible after a missed start" and "run on battery", which a laptop needs.
        xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Runs the backups set up in {escape(APP_NAME)}.</Description></RegistrationInfo>
  <Triggers>{trigger}</Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(command)}</Command>
    <Arguments>{escape(args)}</Arguments>
    <WorkingDirectory>{escape(app_dir())}</WorkingDirectory>
  </Exec></Actions>
</Task>"""
        path = os.path.join(tempfile.gettempdir(), "BackupProgram-task.xml")
        with open(path, "w", encoding="utf-16") as fh:
            fh.write(xml)
        try:
            result = subprocess.run(["schtasks", "/create", "/tn", TASK_NAME, "/xml", path, "/f"],
                                    capture_output=True, text=True, creationflags=flags)
        finally:
            os.remove(path)
    except OSError as exc:
        return str(exc)
    if result.returncode:
        return (result.stderr or result.stdout).strip() or "schtasks failed."
    return None


class BackupWorker(threading.Thread):
    """Runs the backups in order. Talks to the window through a queue."""

    def __init__(self, jobs, out_queue, cancel_event):
        super().__init__(daemon=True)
        self.jobs = jobs
        self.q = out_queue
        self.cancel = cancel_event
        self.source = self.dest = self.src_base = self.dst_base = ""
        self.prefix = ""
        self.block = 1
        self.space_needed = 0

        self.files_copied = 0
        self.files_skipped = 0
        self.files_deleted = 0
        self.bytes_copied = 0
        self.errors = []
        self.error_run = 0

    def log(self, text):
        self.q.put(("log", text))

    def status(self, text):
        self.q.put(("status", self.prefix + text))

    def error(self, text):
        self.errors.append(text)
        self.log("  ERROR: " + text)

    def source_ok(self):
        try:
            return os.path.isdir(self.src_base)
        except OSError:
            return False

    def source_gone(self):
        if self.source_ok():
            return False
        self.error(f"Lost connection to {self.source}. The drive may have been disconnected.")
        return True

    def on_disk(self, size):
        """Space a file of this size takes in the backup: whole blocks only."""
        return -(-size // self.block) * self.block

    def out_of_date(self, rel, src_stat):
        try:
            dst_stat = os.stat(os.path.join(self.dst_base, rel))
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError as exc:
            self.error(f"Could not check {os.path.join(self.dest, rel)}: {exc.strerror or exc}")
            return True

        if stat.S_ISDIR(dst_stat.st_mode):
            return True
        # Either direction counts: a restored older file is still a change.
        if (src_stat.st_size == dst_stat.st_size
                and abs(src_stat.st_mtime - dst_stat.st_mtime) <= TIME_SLOP):
            return False
        self.space_needed -= self.on_disk(dst_stat.st_size)     # the old copy gets replaced
        return True

    def scan(self):
        """List the source and work out what needs copying. Returns None if stopped."""
        files, dirs, failed = {}, {}, set()     # keys are normcase'd relative paths
        jobs, total, checked, tick = [], 0, 0, 0.0

        def rel_of(path):
            return path[len(self.src_base):].lstrip("\\/")

        def problem(exc):
            rel = rel_of(exc.filename or self.src_base)
            self.error(f"Could not open {os.path.join(self.source, rel)}: {exc.strerror or exc}")
            failed.add(os.path.normcase(rel))

        self.q.put(("phase", "scan"))
        self.log(f"Scanning {self.source}")

        for root, subdirs, names in os.walk(self.src_base, onerror=problem):
            if self.cancel.is_set():
                return None
            here = rel_of(root)
            subdirs[:] = [d for d in subdirs if d.lower() not in SKIP_DIRS]
            for name in subdirs:
                rel = os.path.join(here, name)
                dirs[os.path.normcase(rel)] = rel

            for name in names:
                if self.cancel.is_set():
                    return None
                rel = os.path.join(here, name)
                files[os.path.normcase(rel)] = rel      # even if unreadable, so its backup is kept
                checked += 1

                try:
                    info = os.stat(os.path.join(root, name))
                except OSError as exc:
                    self.error(f"Could not read {os.path.join(self.source, rel)}: {exc.strerror or exc}")
                    if self.source_gone():
                        return None
                    continue

                if stat.S_ISDIR(info.st_mode):
                    continue

                if self.out_of_date(rel, info):
                    jobs.append((rel, info.st_size))
                    total += info.st_size
                    self.space_needed += self.on_disk(info.st_size)
                else:
                    self.files_skipped += 1

                now = time.monotonic()
                if now - tick > 0.25:
                    tick = now
                    self.status(f"Scanning: {checked:,} checked, "
                                f"{len(jobs):,} to copy ({nice_size(total)})")

        self.log(f"Found {checked:,} files. {len(jobs):,} need copying ({nice_size(total)}).")
        return jobs, total, files, dirs, failed

    def remove_extras(self, files, dirs, failed):
        """Delete whatever is in the backup but not in the source, and fix names
        whose upper/lower case changed. Folders the scan couldn't read are left alone.
        Returns the keys of source folders the backup already has."""
        present = set()
        if "" in failed:
            self.error("Couldn't list the source, so nothing was deleted from the backup.")
            return present
        if not files and not dirs:
            with os.scandir(self.dst_base) as it:
                if any(e.name.lower() not in SKIP_DIRS for e in it):
                    # Most likely a drive that came up empty, not a real wipe.
                    self.error(f"{self.source} is empty, so nothing was deleted from the backup. "
                               "If you really emptied it, delete the backup yourself.")
            return present

        def problem(exc):
            rel = (exc.filename or self.dst_base)[len(self.dst_base):].lstrip("\\/")
            self.error(f"Could not open {os.path.join(self.dest, rel)}: {exc.strerror or exc}")

        tick = 0.0
        for root, subdirs, names in os.walk(self.dst_base, onerror=problem):
            if self.cancel.is_set():
                return present
            now = time.monotonic()
            if now - tick > 0.25:
                tick = now
                self.status(f"Checking the backup for deleted files: {len(present):,} of "
                            f"{len(dirs):,} folders checked, {self.files_deleted:,} deleted")
            here = root[len(self.dst_base):].lstrip("\\/")
            descend = []
            for name in subdirs:
                if name.lower() in SKIP_DIRS:
                    continue
                key = os.path.normcase(os.path.join(here, name))
                if key not in dirs:
                    self.delete(os.path.join(here, name), is_dir=True)
                    continue
                present.add(key)
                name = self.fix_case(here, name, dirs[key])
                if key not in failed:
                    descend.append(name)
            subdirs[:] = descend

            for name in names:
                key = os.path.normcase(os.path.join(here, name))
                if key not in files:
                    self.delete(os.path.join(here, name))
                else:
                    self.fix_case(here, name, files[key])
        return present

    def fix_case(self, here, name, wanted_rel):
        wanted = os.path.basename(wanted_rel)
        if name == wanted:
            return name
        try:
            os.rename(os.path.join(self.dst_base, here, name), os.path.join(self.dst_base, here, wanted))
        except OSError as exc:
            self.error(f"Could not rename {os.path.join(self.dest, here, name)}: {exc.strerror or exc}")
            return name
        self.log(f"  renamed {os.path.join(here, name)} to {wanted}")
        return wanted

    def delete(self, rel, is_dir=False):
        path = os.path.join(self.dst_base, rel)
        try:
            if is_dir:
                self.status(f"Deleting {os.path.join(self.dest, rel)}")
                shutil.rmtree(path, onerror=force_remove)
            else:
                try:
                    os.remove(path)
                except PermissionError:
                    force_remove(os.remove, path)
        except OSError as exc:
            self.error(f"Could not delete {os.path.join(self.dest, rel)}: {exc.strerror or exc}")
            return
        self.files_deleted += 1
        self.log(f"  - {rel}{os.sep if is_dir else ''}")

    def make_dirs(self, dirs, present):
        """Create the source folders the backup is missing, empty ones included.
        Copying relies on this: it doesn't create folders itself."""
        missing = [rel for key, rel in dirs.items() if key not in present]
        if missing:
            self.log(f"Creating {len(missing):,} missing folders.")
        tick = 0.0
        for n, rel in enumerate(missing, 1):
            if self.cancel.is_set():
                return
            try:
                os.makedirs(os.path.join(self.dst_base, rel), exist_ok=True)
            except OSError as exc:
                self.error(f"Could not create {os.path.join(self.dest, rel)}: {exc.strerror or exc}")
            now = time.monotonic()
            if now - tick > 0.25:
                tick = now
                self.status(f"Creating folders: {n:,} of {len(missing):,}")

    def copy_one(self, rel, count_bytes):
        # Write to a temp name and rename at the end, so a dropped connection
        # can't leave a half-written file that looks complete next time.
        src = os.path.join(self.src_base, rel)
        dst = os.path.join(self.dst_base, rel)
        temp = dst + ".part"

        with open(src, "rb") as fin, open(temp, "wb") as fout:
            while True:
                if self.cancel.is_set():
                    raise InterruptedError
                block = fin.read(CHUNK)
                if not block:
                    break
                fout.write(block)
                count_bytes(len(block))

        shutil.copystat(src, temp)
        try:
            os.replace(temp, dst)
        except PermissionError:
            force_remove(lambda p: os.replace(temp, p), dst)    # old copy was read-only

    def drop_temp(self, rel):
        try:
            os.remove(os.path.join(self.dst_base, rel) + ".part")
        except OSError:
            pass

    def copy_files(self, jobs, total):
        self.q.put(("phase", "copy"))
        done = 0
        tick = 0.0
        last_sent = [0.0]
        start = time.monotonic()

        for n, (rel, size) in enumerate(jobs, 1):
            if self.cancel.is_set():
                return

            before = done

            def count_bytes(amount):
                nonlocal done
                done += amount
                now = time.monotonic()
                if now - last_sent[0] > 0.1:
                    last_sent[0] = now
                    self.q.put(("progress", (done, total)))

            copied = False
            for attempt in range(RETRIES + 1):
                try:
                    self.copy_one(rel, count_bytes)
                    copied = True
                    break
                except InterruptedError:
                    self.drop_temp(rel)
                    return
                except OSError as exc:
                    self.drop_temp(rel)
                    done = before
                    if self.source_gone():
                        return
                    if attempt < RETRIES:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    self.error(f"Could not copy {os.path.join(self.source, rel)}: {exc.strerror or exc}")
                    self.error_run += 1
                    if self.error_run >= ERROR_LIMIT:
                        self.error(f"Giving up after {ERROR_LIMIT} failures in a row.")
                        return

            if copied:
                self.error_run = 0
                self.files_copied += 1
                self.bytes_copied += size
                done = before + size
                self.log(f"  + {rel} ({nice_size(size)})")

            now = time.monotonic()
            if now - tick > 0.2:
                tick = now
                rate = done / max(now - start, 0.001)
                self.q.put(("progress", (done, total)))
                self.status(f"Copying {n:,} of {len(jobs):,}, "
                            f"{nice_size(done)} of {nice_size(total)} "
                            f"({nice_size(rate)}/s)")

        self.q.put(("progress", (total, total)))

    def run_job(self):
        if overlap(self.source, self.dest):
            self.error("The destination can't be the source, a folder inside it, or a folder containing it.")
            return

        if not self.source_ok():
            self.error(f"Can't reach {self.source}. If it's a USB or network drive, "
                       "check that it's connected.")
            return

        try:
            os.makedirs(self.dst_base, exist_ok=True)
        except OSError as exc:
            self.error(f"Can't create {self.dest}: {exc.strerror or exc}")
            return

        self.block = block_size(self.dest)
        self.space_needed = 0
        found = self.scan()
        if found is None:
            return
        jobs, total, files, dirs, failed = found

        present = self.remove_extras(files, dirs, failed)
        if self.cancel.is_set():
            return
        self.make_dirs(dirs, present)
        if self.cancel.is_set():
            return

        if total:
            try:
                free = shutil.disk_usage(self.dest).free
                if free < self.space_needed:
                    self.error(f"Only {nice_size(free)} free but {nice_size(self.space_needed)} "
                               f"needed (this drive uses at least {nice_size(self.block)} per file). "
                               "Copying until the drive fills up.")
            except OSError:
                pass

        if jobs:
            self.copy_files(jobs, total)
        else:
            self.log("No new or changed files.")

    def run(self):
        start = time.monotonic()
        try:
            for n, (source, dest) in enumerate(self.jobs, 1):
                if self.cancel.is_set():
                    break
                self.source, self.dest = os.path.abspath(source), os.path.abspath(dest)
                self.src_base, self.dst_base = winpath(self.source), winpath(self.dest)
                self.prefix = f"[{n}/{len(self.jobs)}] " if len(self.jobs) > 1 else ""
                self.error_run = 0
                self.log(f"{self.prefix}{self.source}  ->  {self.dest}")
                try:
                    self.run_job()
                except Exception as exc:
                    self.error(f"Unexpected problem: {exc!r}")
        finally:
            self.q.put(("done", {
                "copied": self.files_copied,
                "skipped": self.files_skipped,
                "deleted": self.files_deleted,
                "bytes": self.bytes_copied,
                "errors": list(self.errors),
                "stopped": self.cancel.is_set(),
                "seconds": time.monotonic() - start,
            }))


class Window(tk.Tk):

    def __init__(self, auto=False):
        super().__init__()
        self.auto = auto
        self.title(f"{APP_NAME} {VERSION}")
        self.geometry("820x660")
        self.minsize(680, 540)

        self.q = queue.Queue()
        self.worker = None
        self.cancel = threading.Event()
        self.lock = None
        self.log_file = None

        saved = load_settings()
        self.jobs = [list(j) for j in saved.get("jobs", []) if isinstance(j, list) and len(j) == 2]
        sched = saved.get("schedule") or {}

        self.source = tk.StringVar(value=DEFAULT_SOURCE)
        self.dest = tk.StringVar(value="")
        self.status = tk.StringVar(value="Last backup: " + saved["last_run"] if saved.get("last_run") else "Ready")
        self.mode = tk.StringVar(value=sched.get("mode", "Off"))
        self.hours = tk.StringVar(value=str(sched.get("hours", 4)))
        self.at = tk.StringVar(value=sched.get("at", "02:00"))
        self.day = tk.StringVar(value=sched.get("day", "Monday"))
        self.schedule_note = tk.StringVar(value=describe_schedule(sched))

        self.build()
        self.refresh(save=False)
        self.protocol("WM_DELETE_WINDOW", self.quit_app)
        self.after(100, self.check_queue)
        if auto:
            self.iconify()
            self.after(500, self.start)

    def build(self):
        box = ttk.LabelFrame(self, text="Backups (run in order, top to bottom)")
        box.pack(fill="x", padx=8, pady=(8, 4))
        box.columnconfigure(1, weight=1)

        self.tree = ttk.Treeview(box, columns=("from", "to"), show="headings",
                                 height=5, selectmode="browse")
        self.tree.heading("from", text="Copy from")
        self.tree.heading("to", text="Mirror to")
        self.tree.grid(row=0, column=0, columnspan=3, sticky="ew", padx=(6, 0), pady=(4, 0))
        self.tree.bind("<<TreeviewSelect>>", self.picked)

        side = ttk.Frame(box)
        side.grid(row=0, column=3, sticky="n", padx=6, pady=(4, 0))
        ttk.Button(side, text="Move up", width=10, command=lambda: self.move(-1)).pack(pady=1)
        ttk.Button(side, text="Move down", width=10, command=lambda: self.move(1)).pack(pady=1)
        ttk.Button(side, text="Remove", width=10, command=self.remove_job).pack(pady=1)

        for row, label, var, title, text, command in (
                (1, "From:", self.source, "Folder to copy from", "Add", self.add_job),
                (2, "To:", self.dest, "Folder to mirror to", "Update", self.update_job)):
            ttk.Label(box, text=label).grid(row=row, column=0, sticky="w", padx=(6, 0), pady=(6, 0))
            ttk.Entry(box, textvariable=var).grid(row=row, column=1, sticky="ew", padx=6, pady=(6, 0))
            ttk.Button(box, text="Browse", width=10,
                       command=lambda v=var, t=title: self.browse(v, t)).grid(row=row, column=2, pady=(6, 0))
            ttk.Button(box, text=text, width=10, command=command).grid(row=row, column=3, padx=6, pady=(6, 0))

        ttk.Label(box, foreground="gray",
                  text="Each 'Mirror to' folder becomes an exact copy of its 'Copy from' folder. "
                       "Files deleted from the source are deleted from the backup."
                  ).grid(row=3, column=0, columnspan=4, sticky="w", padx=6, pady=(4, 6))

        sched = ttk.LabelFrame(self, text="Automatic backup")
        sched.pack(fill="x", padx=8, pady=4)
        row = ttk.Frame(sched)
        row.pack(fill="x", padx=6, pady=(6, 0))
        ttk.Combobox(row, textvariable=self.mode, values=SCHEDULES, state="readonly",
                     width=16).pack(side="left")

        every = ttk.Frame(row)
        ttk.Label(every, text="every").pack(side="left")
        ttk.Spinbox(every, from_=1, to=24, width=4, textvariable=self.hours).pack(side="left", padx=4)
        ttk.Label(every, text="hours").pack(side="left")
        on = ttk.Frame(row)
        ttk.Label(on, text="on").pack(side="left")
        ttk.Combobox(on, textvariable=self.day, values=DAYS, state="readonly",
                     width=11).pack(side="left", padx=4)
        at = ttk.Frame(row)
        ttk.Label(at, text="at").pack(side="left")
        ttk.Entry(at, textvariable=self.at, width=6).pack(side="left", padx=4)
        ttk.Label(at, text="(24-hour, like 02:00)").pack(side="left")
        self.schedule_parts = {"Off": [], "Every few hours": [every], "Daily": [at], "Weekly": [on, at]}

        self.apply_btn = ttk.Button(row, text="Apply", command=self.apply_schedule)
        self.apply_btn.pack(side="left", padx=8)
        ttk.Label(sched, textvariable=self.schedule_note).pack(fill="x", padx=6, pady=(2, 6))
        self.mode.trace_add("write", lambda *_: self.show_schedule_parts())
        self.show_schedule_parts()

        buttons = ttk.Frame(self)
        buttons.pack(fill="x", padx=8, pady=2)
        self.start_btn = ttk.Button(buttons, text="Start Backup", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(buttons, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(buttons, text="Clear", command=self.clear_log).pack(side="left")
        ttk.Button(buttons, text="Open Log File", command=self.show_log_file).pack(side="left", padx=6)

        self.bar = ttk.Progressbar(self, mode="determinate", maximum=1000)
        self.bar.pack(fill="x", padx=8, pady=6)

        ttk.Label(self, textvariable=self.status, anchor="w").pack(fill="x", padx=8)

        box = ttk.LabelFrame(self, text="Log")
        box.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        self.log_box = tk.Text(box, wrap="none", height=10, state="disabled",
                               font=("Consolas", 9))
        vbar = ttk.Scrollbar(box, orient="vertical", command=self.log_box.yview)
        hbar = ttk.Scrollbar(box, orient="horizontal", command=self.log_box.xview)
        self.log_box.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        self.log_box.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)

    # ---- backup list ----

    def refresh(self, select=None, save=True):
        self.tree.delete(*self.tree.get_children())
        for i, (source, dest) in enumerate(self.jobs):
            self.tree.insert("", "end", iid=str(i), values=(source, dest))
        if select is not None:
            self.tree.selection_set(str(select))
        if save:
            save_settings(jobs=self.jobs)

    def selected(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def picked(self, _event):
        i = self.selected()
        if i is not None:
            self.source.set(self.jobs[i][0])
            self.dest.set(self.jobs[i][1])

    def job_from_fields(self, replacing=None):
        source = self.source.get().strip()
        dest = self.dest.get().strip()

        if not source or not dest:
            messagebox.showwarning(APP_NAME, "Pick a folder to copy from and a folder to mirror to.")
            return None
        if overlap(source, dest):
            messagebox.showerror(APP_NAME, "The destination can't be the source, a folder inside it, "
                                           "or a folder containing it.")
            return None
        for i, (_, other) in enumerate(self.jobs):
            if i != replacing and overlap(dest, other):
                messagebox.showerror(APP_NAME, f"Another backup already mirrors into {other}.\n\n"
                                               "Two backups sharing a folder would delete each "
                                               "other's files.")
                return None

        same_dest = replacing is not None and \
            os.path.normcase(os.path.abspath(dest)) == os.path.normcase(os.path.abspath(self.jobs[replacing][1]))
        if not same_dest:
            try:
                with os.scandir(winpath(dest)) as it:
                    has_files = any(e.name.lower() not in SKIP_DIRS for e in it)
            except OSError:
                has_files = False
            if has_files and not messagebox.askyesno(
                    APP_NAME, f"{dest} already has files in it.\n\n"
                              f"It will become an exact copy of {source}. Anything in it that "
                              f"isn't in {source} will be DELETED.\n\nUse this folder?",
                    icon="warning"):
                return None
        return [source, dest]

    def add_job(self):
        job = self.job_from_fields()
        if job:
            self.jobs.append(job)
            self.refresh(select=len(self.jobs) - 1)

    def update_job(self):
        i = self.selected()
        if i is None:
            messagebox.showinfo(APP_NAME, "Select a backup in the list first.")
            return
        job = self.job_from_fields(replacing=i)
        if job:
            self.jobs[i] = job
            self.refresh(select=i)

    def remove_job(self):
        i = self.selected()
        if i is not None:
            del self.jobs[i]
            self.refresh()

    def move(self, step):
        i = self.selected()
        if i is None or not 0 <= i + step < len(self.jobs):
            return
        self.jobs[i], self.jobs[i + step] = self.jobs[i + step], self.jobs[i]
        self.refresh(select=i + step)

    def browse(self, var, title):
        start = var.get() if os.path.isdir(var.get()) else ""
        chosen = filedialog.askdirectory(title=title, initialdir=start)
        if chosen:
            var.set(os.path.normpath(chosen))

    # ---- schedule ----

    def show_schedule_parts(self):
        for parts in self.schedule_parts.values():
            for part in parts:
                part.pack_forget()
        for part in self.schedule_parts.get(self.mode.get(), []):
            part.pack(side="left", padx=(8, 0), before=self.apply_btn)

    def apply_schedule(self):
        mode = self.mode.get()
        hours, at = 0, (0, 0)
        try:
            if mode == "Every few hours":
                hours = int(self.hours.get())
                if not 1 <= hours <= 24:
                    raise ValueError
            if mode in ("Daily", "Weekly"):
                t = time.strptime(self.at.get().strip(), "%H:%M")
                at = (t.tm_hour, t.tm_min)
        except ValueError:
            messagebox.showerror(APP_NAME, "Use 1 to 24 hours, and a time like 02:00 or 18:30.")
            return
        if mode != "Off" and not self.jobs:
            messagebox.showwarning(APP_NAME, "Add a backup to the list first.")
            return

        problem = set_schedule(mode, hours, at, self.day.get())
        if problem:
            messagebox.showerror(APP_NAME, "Couldn't set up the schedule:\n\n" + problem)
            return
        sched = {"mode": mode, "hours": hours or self.hours.get(), "day": self.day.get(),
                 "at": "%02d:%02d" % at if mode in ("Daily", "Weekly") else self.at.get()}
        save_settings(schedule=sched)
        self.schedule_note.set(describe_schedule(sched))

    # ---- log ----

    def open_log_file(self):
        path = app_file(LOG_NAME)
        try:
            if os.path.getsize(path) > LOG_LIMIT:
                os.replace(path, path + ".old")
        except OSError:
            pass
        try:
            self.log_file = open(path, "a", encoding="utf-8", buffering=1)
        except OSError:
            self.log_file = None

    def close_log_file(self):
        if self.log_file:
            self.log_file.close()
            self.log_file = None

    def write_log(self, text):
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")
        if self.log_file:
            try:
                self.log_file.write(text + "\n")
            except OSError:
                pass

    def clear_log(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def show_log_file(self):
        try:
            os.startfile(app_file(LOG_NAME))
        except OSError:
            messagebox.showinfo(APP_NAME, "There's no log file yet. One is made when a backup runs.")

    # ---- running ----

    def complain(self, text):
        if not self.auto:
            messagebox.showwarning(APP_NAME, text)
            return
        self.open_log_file()
        self.write_log(time.strftime("%d %b %Y %H:%M:%S ") + "Scheduled backup didn't run: " + text)
        self.close_log_file()
        self.destroy()

    def start(self):
        if not self.jobs:
            self.complain("Add at least one backup to the list first.")
            return
        try:
            self.lock = take_lock()
        except OSError as exc:
            self.complain(f"Couldn't start: {exc}")
            return
        if self.lock is None:
            self.complain("Another backup is already running, maybe a scheduled one.")
            return

        self.open_log_file()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.bar.configure(mode="determinate", value=0)
        self.write_log("=" * 70)
        self.write_log(time.strftime("Started %d %b %Y at %H:%M:%S") +
                       (" (scheduled)" if self.auto else ""))

        self.cancel = threading.Event()
        self.worker = BackupWorker([list(j) for j in self.jobs], self.q, self.cancel)
        self.worker.start()

    def stop(self):
        if self.worker and self.worker.is_alive():
            self.cancel.set()
            self.status.set("Stopping")
            self.stop_btn.configure(state="disabled")

    def check_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()

                if kind == "log":
                    self.write_log(payload)
                elif kind == "status":
                    self.status.set(payload)
                elif kind == "phase":
                    if payload == "scan":
                        self.bar.configure(mode="indeterminate")
                        self.bar.start(12)
                    else:
                        self.bar.stop()
                        self.bar.configure(mode="determinate", value=0)
                elif kind == "progress":
                    done, total = payload
                    share = (done / total) if total else 1.0
                    self.bar.configure(value=max(0, min(1000, int(share * 1000))))
                elif kind == "done":
                    self.finished(payload)
                    if self.auto:
                        return
        except queue.Empty:
            pass
        self.after(100, self.check_queue)

    def finished(self, result):
        self.bar.stop()
        self.bar.configure(mode="determinate")
        if not result["stopped"] and not result["errors"]:
            self.bar.configure(value=1000)

        minutes, seconds = divmod(int(result["seconds"]), 60)
        if result["stopped"]:
            headline = "Stopped"
        elif result["errors"]:
            headline = "Finished with problems"
        else:
            headline = "Finished"

        counts = (f"copied {result['copied']:,} ({nice_size(result['bytes'])}), "
                  f"deleted {result['deleted']:,}, unchanged {result['skipped']:,}, "
                  f"{len(result['errors']):,} problem(s)")
        self.write_log(f"{headline} after {minutes}m {seconds}s: {counts}.")
        self.write_log("")
        self.status.set(f"{headline}: {counts}.")
        save_settings(last_run=time.strftime("%d %b %Y %H:%M ") + f"{headline.lower()}, {counts}"
                      + (" (scheduled)" if self.auto else ""))

        self.close_log_file()
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.worker = None

        if self.auto:
            # No pop-ups: one left open would block every later scheduled run.
            self.destroy()
        elif result["errors"]:
            shown = "\n".join("- " + e for e in result["errors"][:5])
            if len(result["errors"]) > 5:
                shown += f"\n\nand {len(result['errors']) - 5} more, see the log."
            messagebox.showwarning(APP_NAME, headline + ".\n\n" + shown)
        elif not result["stopped"]:
            messagebox.showinfo(APP_NAME, f"Backup finished: {counts}.")

    def quit_app(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_NAME, "A backup is running. Stop it and close?"):
                return
            self.cancel.set()
            self.worker.join(timeout=5)
        self.destroy()


if __name__ == "__main__":
    Window(auto="--auto" in sys.argv).mainloop()
