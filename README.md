# File Sync Program

Windows app that mirrors folders to backup locations: local folders, USB drives or network drives.

- **Exact mirror.** Each backup ends up an exact copy of its source. New and changed files are copied, empty folders are created, and anything deleted or renamed in the source is deleted or renamed in the backup.
- **Backups in sequence.** Make a list like Desktop → USB, then USB → network drive. They run top to bottom; use **Move up** / **Move down** to set the order.
- **Automatic backups.** Every few hours, daily or weekly, through Windows Task Scheduler, so they run even when the app is closed. A run missed because the PC was off or asleep happens at the next chance. Every run is added to `backup_log.txt` next to the app.

Nothing is deleted from a backup when its source can't be reached or comes up empty. Source folders that can't be read keep their existing backup untouched.

## Download and run

```
curl.exe -LO https://github.com/pf0952/file-sync-program/releases/latest/download/BackupProgram.exe
.\BackupProgram.exe
```

Works in Command Prompt and PowerShell. The exe isn't code-signed, so Windows may show a SmartScreen warning: click **More info**, then **Run anyway**.

If you move the exe after setting a schedule, click **Apply** again so the schedule points to the new location.

## Build from source

```
pip install pyinstaller
pyinstaller --onefile --windowed --name BackupProgram backup_program.py
```

Self-check for the mirror logic: `python test_backup.py`
