#!/usr/bin/env python3
"""
Free Up Space macOS - A tool to move large applications to removable drives
to free up space on your Mac's main drive.
"""

import argparse
import difflib
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, List, Tuple, Optional
from datetime import datetime, timezone

try:
    from rich.console import Console
    from rich.table import Table
    from rich.prompt import Prompt, Confirm
    from rich.panel import Panel
    from rich.progress import (
        Progress,
        SpinnerColumn,
        TextColumn,
        BarColumn,
        TaskProgressColumn,
    )
    from rich.text import Text
    from rich import box
except ImportError:
    print("Error: rich library not found. Please install it with: pip install rich")
    sys.exit(1)

console = Console()


class ActionLogger:
    """Append-only JSONL log of every meaningful action this script performs.

    One JSON object is written per line to ``free-up-space-macos.log.jsonl``
    next to this script. Logging is best-effort: any I/O or serialization
    failure is silently swallowed so a flaky disk or permission issue can
    never interrupt the main workflow.

    Record shape::

        {
          "ts":      "2026-05-15T20:30:11+00:00",   # ISO 8601 UTC
          "session": "20260515T203011Z",            # stable id per run
          "user":    "durant",                       # honors SUDO_USER
          "action":  "restore_app_from_tm",          # snake_case verb
          "result":  "success" | "failure" | "started" | "skipped" | "completed",
          "details": { ... action-specific keys ... }  # optional
        }
    """

    LOG_FILENAME = "free-up-space-macos.log.jsonl"

    def __init__(self, path: Optional[Path] = None):
        self.path = path or (Path(__file__).resolve().parent / self.LOG_FILENAME)
        self._session_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        # Identify the human user even when invoked under sudo
        self._user = (
            os.environ.get("SUDO_USER") or os.environ.get("USER") or "unknown"
        )

    def log(self, action: str, result: str = "completed", **details: Any) -> None:
        try:
            record: dict = {
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "session": self._session_id,
                "user": self._user,
                "action": action,
                "result": result,
            }
            if details:
                record["details"] = details
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, default=str) + "\n")
        except Exception:
            pass  # logging must never break the main flow


action_log = ActionLogger()


def check_root_privileges():
    """Check if the script is running with root privileges."""
    if os.geteuid() != 0:
        console.print(
            Panel.fit(
                "[bold red]Root privileges required![/bold red]\n\n"
                "This script needs to run with sudo to access /Applications and /Volumes.\n"
                "Please run it with:\n\n"
                "[bold cyan]sudo python free-up-space-macos.py[/bold cyan]",
                border_style="red",
                title="Permission Error",
            )
        )
        sys.exit(1)


class AppInfo:
    """Represents information about a macOS application."""

    def __init__(self, path: Path):
        self.path = path
        self.name = path.stem
        self.size_bytes = self._calculate_size()
        self.size_gb = self.size_bytes / (1024**3)

    def _calculate_size(self) -> int:
        """Calculate the total size of the application bundle."""
        total_size = 0
        try:
            for dirpath, dirnames, filenames in os.walk(self.path):
                for filename in filenames:
                    filepath = os.path.join(dirpath, filename)
                    try:
                        total_size += os.path.getsize(filepath)
                    except (OSError, FileNotFoundError):
                        continue
        except (OSError, FileNotFoundError):
            pass
        return total_size

    def __str__(self) -> str:
        return f"{self.name} ({self.size_gb:.2f} GB)"


class TimeManagementStrategy:
    """Handles Time Machine-based application management."""

    def __init__(self, applications_dir: Optional[Path] = None):
        self.applications_dir = applications_dir or Path("/Applications")
        self.tm_volume = None
        self.last_backup_time = None

    def check_availability(self) -> bool:
        """Check if Time Machine is configured and has backups available."""
        import subprocess

        try:
            # Check if Time Machine is enabled
            result = subprocess.run(
                ["tmutil", "destinationinfo"], capture_output=True, text=True, timeout=5
            )

            # If tmutil returns 0 and has output, TM is configured
            if result.returncode == 0 and result.stdout.strip():
                return True

            return False
        except Exception:
            return False

    def find_backup_volume(self) -> Optional[Path]:
        """Find the Time Machine backup volume."""
        import subprocess

        try:
            # Try to get destination info
            result = subprocess.run(
                ["tmutil", "destinationinfo"], capture_output=True, text=True, timeout=5
            )

            if result.returncode == 0:
                # Parse output to find mount point
                for line in result.stdout.split("\n"):
                    if "Mount Point" in line:
                        mount_point = line.split(":", 1)[1].strip()
                        self.tm_volume = Path(mount_point)
                        return self.tm_volume

            # Fallback: Look for common TM volume patterns
            volumes_dir = Path("/Volumes")
            for vol in volumes_dir.iterdir():
                if vol.is_dir():
                    # Check for .backupdb or APFS TM indicators
                    backupdb = vol / "Backups.backupdb"
                    if backupdb.exists():
                        self.tm_volume = vol
                        return vol

                    # Check for APFS TM snapshot indicators
                    if "Time Machine" in vol.name or "Backup" in vol.name:
                        # Try to verify it's actually a TM volume
                        result = subprocess.run(
                            ["tmutil", "destinationinfo"],
                            capture_output=True,
                            text=True,
                        )
                        if str(vol) in result.stdout:
                            self.tm_volume = vol
                            return vol

            return None
        except Exception:
            return None

    def get_last_backup_time(self) -> Optional[datetime]:
        """Get the timestamp of the last Time Machine backup."""
        import subprocess

        try:
            result = subprocess.run(
                ["tmutil", "latestbackup"], capture_output=True, text=True, timeout=5
            )

            if result.returncode == 0:
                # The output is a path like: /Volumes/.../2024-10-25-123456
                backup_path = result.stdout.strip()

                # Try to extract date from path
                import re

                match = re.search(r"(\d{4}-\d{2}-\d{2})-(\d{6})", backup_path)
                if match:
                    date_str = match.group(1)
                    time_str = match.group(2)
                    # Parse into datetime
                    dt_str = (
                        f"{date_str} {time_str[:2]}:{time_str[2:4]}:{time_str[4:6]}"
                    )
                    self.last_backup_time = datetime.strptime(
                        dt_str, "%Y-%m-%d %H:%M:%S"
                    )
                    return self.last_backup_time

            return None
        except Exception:
            return None

    def verify_apps_in_backup(self, apps: List[AppInfo]) -> List[AppInfo]:
        """
        Guide user to verify which apps exist in Time Machine backup.
        Returns list of apps confirmed to be in backup.
        """
        console.print(
            "\n[bold yellow]⚠️  IMPORTANT: Time Machine Verification Required[/bold yellow]\n"
        )
        console.print(
            "Before deleting apps, you need to verify they exist in Time Machine:\n"
        )
        console.print("1. Click Time Machine icon in menu bar")
        console.print("2. Select 'Enter Time Machine' or 'Browse Time Machine Backups'")
        console.print("3. Navigate to /Applications folder")
        console.print("4. Go back a few days in time (before recent changes)")
        console.print("5. Verify each app below exists in your backups\n")

        input("Press ENTER when ready to verify apps...")
        console.print()

        verified_apps = []

        console.print("[bold]Verify each app exists in Time Machine backup:[/bold]\n")

        for app in apps:
            response = Confirm.ask(
                f"  {app.name} ({app.size_gb:.2f} GB) - Exists in Time Machine?",
                default=False,
            )

            if response:
                verified_apps.append(app)
                console.print(
                    f"  [green]✓[/green] {app.name} marked for deletion (verified in TM)"
                )
            else:
                console.print(
                    f"  [yellow]⚠[/yellow] {app.name} skipped (not in TM or not verified)"
                )

        return verified_apps

    def delete_verified_apps(self, apps: List[AppInfo]) -> bool:
        """Delete apps that have been verified to exist in Time Machine."""
        import subprocess

        console.print(f"\n[bold]Deleting {len(apps)} verified applications...[/bold]\n")

        success_count = 0
        failed_apps = []

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:

            for app in apps:
                task = progress.add_task(f"Deleting {app.name}...", total=100)

                try:
                    # Remove any flags that might prevent deletion
                    progress.update(task, completed=25)
                    subprocess.run(
                        ["chflags", "-R", "nouchg", str(app.path)],
                        capture_output=True,
                        text=True,
                    )
                    subprocess.run(
                        ["chflags", "-R", "noschg", str(app.path)],
                        capture_output=True,
                        text=True,
                    )

                    # Delete the app
                    progress.update(task, completed=50)
                    shutil.rmtree(app.path)

                    progress.update(task, completed=100)
                    console.print(f"[green]✓[/green] Deleted {app.name}")
                    success_count += 1
                    action_log.log(
                        "delete_verified_app",
                        result="success",
                        app=app.name,
                        path=str(app.path),
                        size_gb=round(app.size_gb, 3),
                    )

                except Exception as e:
                    console.print(f"[red]✗[/red] Failed to delete {app.name}: {e}")
                    failed_apps.append(app.name)
                    progress.update(task, completed=100)
                    action_log.log(
                        "delete_verified_app",
                        result="failure",
                        app=app.name,
                        path=str(app.path),
                        size_gb=round(app.size_gb, 3),
                        error=str(e),
                    )

        console.print()

        if failed_apps:
            console.print(
                f"[yellow]⚠[/yellow] Failed to delete {len(failed_apps)} apps:"
            )
            for app_name in failed_apps:
                console.print(f"  - {app_name}")
            console.print("\nYou may need to delete these manually.")
            return False

        return success_count == len(apps)

    def guide_restoration(self) -> None:
        """Provide step-by-step guide for restoring apps from Time Machine."""
        console.print(
            "\n[bold cyan]═══════════════════════════════════════════════════════[/bold cyan]"
        )
        console.print("[bold]To Restore Apps from Time Machine:[/bold]\n")
        console.print("1. Click the Time Machine icon in your menu bar")
        console.print("   (or use Spotlight to search 'Time Machine')")
        console.print("2. Select 'Enter Time Machine' or 'Browse Time Machine Backups'")
        console.print("3. Navigate to /Applications folder")
        console.print("4. Go back in time to find the apps you want")
        console.print("5. Select the apps you want to restore")
        console.print("6. Click the 'Restore' button")
        console.print("7. Time Machine will restore with correct permissions!\n")
        console.print(
            "[dim]Note: You can also run this script with --restore-from-tm[/dim]"
        )
        console.print(
            "[bold cyan]═══════════════════════════════════════════════════════[/bold cyan]\n"
        )

    def restore_latest_app_from_tm(
        self, app_name: str, assume_yes: bool = False
    ) -> bool:
        """Restore /Applications/<app_name> from the newest TM backup containing it.

        Restore into a private staging directory before replacing an existing
        app. Keep the original until installation succeeds, and roll back if
        installation fails. Returns True on success.
        """
        import subprocess

        app_name = app_name.strip()
        if (
            app_name in {"", ".", "..", ".app"}
            or any(c in app_name for c in ("/", "\\"))
            or any(ord(c) < 32 or ord(c) == 127 for c in app_name)
        ):
            console.print("[red]✗ Provide an app name, not a path[/red]")
            action_log.log(
                "restore_app_from_tm", result="failure",
                app=app_name, reason="invalid_app_name",
            )
            return False
        if not app_name.endswith(".app"):
            app_name = f"{app_name}.app"

        console.print(
            f"\n[bold]Restoring [cyan]{app_name}[/cyan] from Time Machine...[/bold]"
        )

        try:
            result = subprocess.run(
                ["tmutil", "listbackups"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as e:
            console.print(f"[red]✗ Failed to list backups: {e}[/red]")
            action_log.log(
                "restore_app_from_tm", result="failure", app=app_name,
                reason="tmutil_listbackups_exception", error=str(e),
            )
            return False

        if result.returncode != 0 or not result.stdout.strip():
            console.print(
                "[red]✗ No Time Machine backups available "
                "(`tmutil listbackups` returned nothing).[/red]"
            )
            if result.stderr.strip():
                console.print(f"[red]{result.stderr.strip()}[/red]")
            console.print(
                "[dim]Tip: ensure the TM drive is mounted and that the "
                "terminal has Full Disk Access "
                "(System Settings → Privacy & Security → Full Disk Access).[/dim]"
            )
            action_log.log(
                "restore_app_from_tm",
                result="failure",
                app=app_name,
                reason="tmutil_listbackups_empty",
                stderr=result.stderr.strip() or None,
            )
            return False

        backups = [b for b in result.stdout.splitlines() if b.strip()]
        if not backups:
            console.print("[red]✗ No backups found[/red]")
            action_log.log(
                "restore_app_from_tm",
                result="failure",
                app=app_name,
                reason="no_backups",
            )
            return False

        candidate_subs = (
            "Macintosh HD - Data/Applications",
            "Macintosh HD/Applications",
            "Data/Applications",
            "Applications",
        )

        source: Optional[Path] = None
        for backup in reversed(backups):  # newest first
            backup_path = Path(backup)
            for sub in candidate_subs:
                candidate = backup_path / sub / app_name
                try:
                    if candidate.is_dir() and not candidate.is_symlink():
                        source = candidate
                        break
                except (OSError, PermissionError):
                    continue
            if source:
                break

        if not source:
            console.print(
                f"[red]✗ No Time Machine backup contained {app_name}[/red]"
            )
            console.print(
                f"[dim]Searched {len(backups)} backups under: "
                f"{', '.join(candidate_subs)}[/dim]"
            )
            action_log.log(
                "restore_app_from_tm",
                result="failure",
                app=app_name,
                reason="not_in_any_backup",
                backups_searched=len(backups),
            )
            return False

        console.print(f"[green]✓ Found:[/green] {source}")

        dest = self.applications_dir / app_name
        if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
            console.print(f"[red]✗ Refusing to replace a symlink or file: {dest}[/red]")
            action_log.log(
                "restore_app_from_tm", result="failure", app=app_name,
                reason="unsafe_destination", dest=str(dest),
            )
            return False

        original_stat = dest.stat() if dest.exists() else None
        original_identity = (
            (original_stat.st_dev, original_stat.st_ino) if original_stat else None
        )
        if original_identity is not None and not assume_yes:
            if not Confirm.ask(
                f"[yellow]{app_name} already exists at {dest}. "
                "Replace it after restoring a fresh copy?[/yellow]",
                default=False,
            ):
                console.print("[yellow]Skipped[/yellow]")
                action_log.log(
                    "restore_app_from_tm", result="skipped", app=app_name,
                    reason="dest_exists_user_declined", dest=str(dest),
                )
                return False

        staging: Optional[Path] = None
        previous: Optional[Path] = None
        installed = False
        try:
            # Stage on the same filesystem so installation uses renames.
            staging = Path(tempfile.mkdtemp(
                prefix=".free-up-space-restore-", dir=self.applications_dir,
            ))
            restored = staging / app_name
            previous = staging / "original" / app_name
            previous.parent.mkdir()
            console.print(f"[dim]Restoring {source} into {staging}...[/dim]")
            restore = subprocess.run(
                ["tmutil", "restore", str(source), str(restored)],
                capture_output=True,
                text=True,
            )
            if restore.returncode != 0:
                raise RuntimeError(
                    f"tmutil restore exited {restore.returncode}: "
                    f"{restore.stderr.strip()}"
                )
            if restored.is_symlink() or not restored.is_dir():
                raise RuntimeError("tmutil did not create an app directory")

            # Recheck after the potentially long restore operation.
            if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
                raise RuntimeError(f"Destination became a symlink or file: {dest}")
            current_stat = dest.stat() if dest.exists() else None
            current_identity = (
                (current_stat.st_dev, current_stat.st_ino) if current_stat else None
            )
            if current_identity != original_identity:
                raise RuntimeError("Destination changed during restore; leaving it untouched")
            try:
                if dest.exists():
                    dest.rename(previous)
                restored.rename(dest)
                installed = True
            except BaseException:
                # Also roll back on Ctrl-C; never delete the only original copy.
                if previous.exists() and not os.path.lexists(dest):
                    previous.rename(dest)
                raise
        except Exception as e:
            console.print(f"[red]✗ Restore failed: {e}[/red]")
            action_log.log(
                "restore_app_from_tm", result="failure", app=app_name,
                reason="restore_or_install_failed", error=str(e),
                source=str(source), dest=str(dest),
            )
            return False
        finally:
            if staging is not None:
                if previous is not None and previous.exists() and not installed:
                    console.print(
                        f"[yellow]Original app preserved at {previous}; "
                        "automatic rollback could not finish.[/yellow]"
                    )
                    action_log.log(
                        "restore_app_from_tm", result="failure", app=app_name,
                        reason="original_preserved_for_recovery", path=str(previous),
                    )
                else:
                    try:
                        shutil.rmtree(staging)
                    except OSError as e:
                        console.print(
                            f"[yellow]Could not remove staging folder {staging}: {e}[/yellow]"
                        )
                        action_log.log(
                            "restore_cleanup", result="failure", app=app_name,
                            path=str(staging), error=str(e),
                        )

        console.print(f"[bold green]✓ Restored[/bold green] {dest}")
        action_log.log(
            "restore_app_from_tm",
            result="success",
            app=app_name,
            source=str(source),
            dest=str(dest),
        )
        return True

    def restore_apps_from_tm(
        self, app_names: List[str], assume_yes: bool = False
    ) -> Tuple[int, List[str]]:
        """Restore many apps from Time Machine.

        Blank entries and ``#``-prefixed comments are skipped. Returns
        ``(success_count, failed_names)``.
        """
        success = 0
        failed: List[str] = []
        for raw in app_names:
            name = raw.strip()
            if not name or name.startswith("#"):
                continue
            if self.restore_latest_app_from_tm(name, assume_yes=assume_yes):
                success += 1
            else:
                failed.append(name)

        console.print(
            f"\n[bold]Time Machine restore summary:[/bold] "
            f"[green]{success} succeeded[/green], "
            f"[red]{len(failed)} failed[/red]"
        )
        if failed:
            console.print("[red]Failed:[/red]")
            for f in failed:
                console.print(f"  - {f}")
        return success, failed


class SpaceManager:
    """Main class for managing application storage."""

    def __init__(self):
        self.applications_dir = Path("/Applications")
        self.volumes_dir = Path("/Volumes")
        self.tm_strategy = TimeManagementStrategy()

        # Applications that should never be moved due to system integration or security
        self.protected_apps = {
            "1Password.app",
            "Obsidian.app",
        }

    def get_applications(self) -> List[AppInfo]:
        """Get all applications from /Applications directory."""
        apps = []

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("Scanning applications...", total=None)

            try:
                for app_path in self.applications_dir.iterdir():
                    if app_path.is_dir() and app_path.suffix == ".app":
                        # Skip protected applications
                        if app_path.name in self.protected_apps:
                            console.print(
                                f"[dim]Skipping {app_path.name} (protected)[/dim]"
                            )
                            continue
                        apps.append(AppInfo(app_path))
            except PermissionError:
                console.print(
                    "[red]Error: Permission denied accessing /Applications[/red]"
                )
                sys.exit(1)

        # Sort by size (largest first)
        apps.sort(key=lambda x: x.size_bytes, reverse=True)
        return apps

    def get_current_free_space(self) -> float:
        """Get current free space on the main drive in GB."""
        try:
            import shutil

            # Get disk usage for the root filesystem
            total, used, free = shutil.disk_usage("/")
            return free / (1024**3)  # Convert bytes to GB
        except Exception:
            return 0.0

    def calculate_space_to_free(self, target_free_gb: float) -> float:
        """Calculate how much space needs to be freed to reach target free space."""
        current_free_gb = self.get_current_free_space()
        space_needed = target_free_gb - current_free_gb
        return max(0.0, space_needed)  # Don't return negative values

    def select_apps_for_target_free_space(
        self, apps: List[AppInfo], target_free_gb: float
    ) -> Tuple[List[AppInfo], float, float]:
        """Select applications to reach target free space. Returns (selected_apps, space_to_free, current_free)."""
        current_free_gb = self.get_current_free_space()
        space_to_free_gb = self.calculate_space_to_free(target_free_gb)

        if space_to_free_gb <= 0:
            return [], 0.0, current_free_gb

        selected_apps = []
        total_size_gb = 0.0

        for app in apps:
            if total_size_gb >= space_to_free_gb:
                break
            selected_apps.append(app)
            total_size_gb += app.size_gb

        return selected_apps, space_to_free_gb, current_free_gb

    def check_apps_in_use(self, apps: List[AppInfo]) -> List[AppInfo]:
        """Check which applications are currently in use."""
        apps_in_use = []

        console.print("\n[bold]Checking for running applications...[/bold]")

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("Checking applications...", total=len(apps))

            for app in apps:
                if self._check_app_in_use(app.path):
                    apps_in_use.append(app)
                progress.advance(task)

        return apps_in_use

    def show_close_apps_instructions(self, apps_in_use: List[AppInfo]):
        """Show instructions for closing running applications."""
        if not apps_in_use:
            return

        console.print("\n[bold yellow]To close running applications:[/bold yellow]")
        console.print("[dim]1. Use Command+Q to quit each application[/dim]")
        console.print("[dim]2. Or use Activity Monitor to force quit if needed[/dim]")
        console.print(
            "[dim]3. Check for background processes in Activity Monitor[/dim]"
        )

        # Show specific processes if possible
        for app in apps_in_use:
            try:
                import subprocess

                result = subprocess.run(["ps", "aux"], capture_output=True, text=True)
                if result.returncode == 0:
                    lines = result.stdout.split("\n")
                    matching_processes = [
                        line for line in lines if app.name.lower() in line.lower()
                    ]
                    if matching_processes:
                        console.print(f"\n[bold]Processes for {app.name}:[/bold]")
                        for process in matching_processes[:3]:  # Show first 3 matches
                            parts = process.split()
                            if len(parts) > 1:
                                pid = parts[1]
                                console.print(
                                    f"[dim]  PID {pid}: {' '.join(parts[10:])}[/dim]"
                                )
            except Exception:
                pass

    def display_apps_table(
        self, apps: List[AppInfo], title: str = "Applications", numbered: bool = False
    ):
        """Display applications in a formatted table."""
        table = Table(title=title, box=box.ROUNDED)

        if numbered:
            table.add_column("#", style="dim", justify="right", width=4)

        table.add_column("Name", style="cyan", no_wrap=True)
        table.add_column("Size (GB)", style="magenta", justify="right")
        table.add_column("Path", style="dim")

        for idx, app in enumerate(apps, 1):
            if numbered:
                table.add_row(str(idx), app.name, f"{app.size_gb:.2f}", str(app.path))
            else:
                table.add_row(app.name, f"{app.size_gb:.2f}", str(app.path))

        console.print(table)

    def get_available_volumes(self) -> List[Path]:
        """Get list of available volumes (removable drives)."""
        volumes = []
        try:
            for volume in self.volumes_dir.iterdir():
                if volume.is_dir() and volume.name not in [
                    "Macintosh HD",
                    "Preboot",
                    "Recovery",
                ]:
                    volumes.append(volume)
        except PermissionError:
            console.print("[red]Error: Permission denied accessing /Volumes[/red]")
            sys.exit(1)

        return volumes

    def is_app_protected(self, app_path: Path) -> bool:
        """Check if an application is protected and should not be moved."""
        return app_path.name in self.protected_apps

    def get_protected_apps(self) -> List[str]:
        """Get list of protected application names."""
        return list(self.protected_apps)

    def display_protected_apps_info(self) -> None:
        """Display information about protected applications."""
        if self.protected_apps:
            console.print(
                f"\n[bold cyan]🔒 Protected Applications (will not be moved):[/bold cyan]"
            )
            for app_name in sorted(self.protected_apps):
                console.print(f"[dim]  • {app_name}[/dim]")
            console.print(
                f"[dim]These apps have system integration or security features that require them to stay in /Applications[/dim]"
            )

    def select_volume(self) -> Optional[Path]:
        """Prompt user to select a volume for storing applications."""
        volumes = self.get_available_volumes()

        if not volumes:
            console.print("[red]No removable drives found in /Volumes[/red]")
            return None

        # Check for rPi_1T volume specifically
        rpi_volume = None
        for volume in volumes:
            if volume.name == "rPi_1T":
                rpi_volume = volume
                break

        if rpi_volume:
            # Check for existing backup folders on rPi_1T
            existing_backups = self.find_backup_folders(rpi_volume)

            if len(existing_backups) == 1:
                # Found exactly one backup folder on rPi_1T
                console.print(f"\n[bold]Found existing backup folder on rPi_1T:[/bold]")
                console.print(f"[green]{existing_backups[0].name}[/green]")

                # Count apps in the existing folder
                app_count = len(
                    [
                        f
                        for f in existing_backups[0].iterdir()
                        if f.is_dir() and f.suffix == ".app"
                    ]
                )
                console.print(f"[dim]Contains {app_count} applications[/dim]")

                console.print("\n[bold]Choose an option:[/bold]")
                console.print("1. Reuse existing backup folder")
                console.print("2. Create new backup folder on rPi_1T")
                console.print("3. Select different volume")

                while True:
                    try:
                        choice = Prompt.ask("Select option (number)", default="1")
                        if choice == "1":
                            # Reuse existing folder
                            return rpi_volume, existing_backups[0]
                        elif choice == "2":
                            # Create new folder on rPi_1T
                            return rpi_volume, None
                        elif choice == "3":
                            # Show other volumes
                            break
                        else:
                            console.print(
                                "[red]Invalid selection. Please try again.[/red]"
                            )
                    except ValueError:
                        console.print("[red]Please enter a valid number.[/red]")
            elif len(existing_backups) > 1:
                # Multiple backup folders on rPi_1T - show them
                console.print(
                    f"\n[bold]Found {len(existing_backups)} backup folders on rPi_1T:[/bold]"
                )
                for i, folder in enumerate(existing_backups, 1):
                    app_count = len(
                        [
                            f
                            for f in folder.iterdir()
                            if f.is_dir() and f.suffix == ".app"
                        ]
                    )
                    console.print(f"{i}. {folder.name} ({app_count} apps)")

                console.print(
                    f"{len(existing_backups) + 1}. Create new backup folder on rPi_1T"
                )
                console.print(f"{len(existing_backups) + 2}. Select different volume")

                while True:
                    try:
                        choice = Prompt.ask("Select option (number)", default="1")
                        choice_idx = int(choice) - 1
                        if 0 <= choice_idx < len(existing_backups):
                            # Reuse selected existing folder
                            return rpi_volume, existing_backups[choice_idx]
                        elif choice_idx == len(existing_backups):
                            # Create new folder on rPi_1T
                            return rpi_volume, None
                        elif choice_idx == len(existing_backups) + 1:
                            # Show other volumes
                            break
                        else:
                            console.print(
                                "[red]Invalid selection. Please try again.[/red]"
                            )
                    except ValueError:
                        console.print("[red]Please enter a valid number.[/red]")

        # Show all available volumes (including rPi_1T if no existing backups or user chose different volume)
        console.print("\n[bold]Available volumes:[/bold]")
        for i, volume in enumerate(volumes, 1):
            console.print(f"{i}. {volume.name} ({volume})")

        while True:
            try:
                choice = Prompt.ask("Select volume (number)", default="1")
                choice_idx = int(choice) - 1
                if 0 <= choice_idx < len(volumes):
                    return volumes[choice_idx], None
                else:
                    console.print("[red]Invalid selection. Please try again.[/red]")
            except ValueError:
                console.print("[red]Please enter a valid number.[/red]")

    def create_backup_folder(
        self, volume: Path, existing_folder: Optional[Path] = None
    ) -> Path:
        """Create a timestamped backup folder on the selected volume, or reuse existing folder."""
        if existing_folder:
            console.print(
                f"[green]Reusing existing backup folder: {existing_folder}[/green]"
            )
            return existing_folder

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_folder = volume / f"AppBackup_{timestamp}"
        backup_folder.mkdir(exist_ok=True)
        return backup_folder

    def _remove_extended_attributes(self, path: Path) -> bool:
        """Remove extended attributes from a file or directory."""
        try:
            # Use xattr to remove all extended attributes
            # Note: macOS xattr doesn't support -r flag, use -c only on each file
            import subprocess

            # Clear attributes on the main path
            subprocess.run(["xattr", "-c", str(path)], capture_output=True, text=True)

            # Recursively clear attributes on all files inside (suppress errors for protected files)
            subprocess.run(
                ["find", str(path), "-exec", "xattr", "-c", "{}", ";"],
                capture_output=True,
                text=True,
            )
            return True
        except Exception:
            return False

    def _fix_permissions_recursively(self, path: Path) -> bool:
        """Fix permissions recursively for a directory."""
        try:
            import subprocess

            # Use chmod recursively to fix permissions
            result = subprocess.run(
                ["chmod", "-R", "755", str(path)], capture_output=True, text=True
            )
            return result.returncode == 0
        except Exception:
            return False

    def _check_system_protection(self, path: Path) -> bool:
        """Check if a path has system protection that prevents moving."""
        try:
            import subprocess

            # Check for system integrity protection
            result = subprocess.run(
                ["ls", "-lO", str(path)], capture_output=True, text=True
            )
            if result.returncode == 0:
                # Look for "restricted" flag
                return "restricted" in result.stdout
            return False
        except Exception:
            return False

    def _check_app_in_use(self, app_path: Path) -> bool:
        """Check if an application is currently running."""
        try:
            import subprocess

            # Check if any process is using files in the app bundle
            result = subprocess.run(
                ["lsof", str(app_path)], capture_output=True, text=True
            )
            return result.returncode == 0 and result.stdout.strip()
        except Exception:
            return False

    def move_apps_to_volume(
        self, apps: List[AppInfo], backup_folder: Path
    ) -> Tuple[bool, List[AppInfo]]:
        """Move applications to the backup folder. Returns (success, failed_apps)."""
        console.print(f"\n[bold]Moving applications to: {backup_folder}[/bold]")
        failed_apps = []

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:

            for app in apps:
                task = progress.add_task(f"Moving {app.name}...", total=100)

                try:
                    destination = backup_folder / app.path.name

                    # Check if app is protected
                    if self.is_app_protected(app.path):
                        console.print(
                            f"[yellow]⚠[/yellow] {app.name} is protected and cannot be moved"
                        )
                        failed_apps.append(app)
                        continue

                    # Check if app is in use
                    if self._check_app_in_use(app.path):
                        console.print(
                            f"[yellow]⚠[/yellow] {app.name} appears to be in use. Attempting to force move..."
                        )

                    # Check for system protection
                    progress.update(task, completed=10)
                    if self._check_system_protection(app.path):
                        console.print(
                            f"[yellow]⚠[/yellow] {app.name} has system protection. Attempting to bypass..."
                        )

                    # Remove extended attributes that might prevent moving
                    progress.update(task, completed=25)
                    if not self._remove_extended_attributes(app.path):
                        console.print(
                            f"[yellow]⚠[/yellow] Could not remove extended attributes from {app.name}"
                        )

                    # Fix permissions recursively
                    progress.update(task, completed=40)
                    if not self._fix_permissions_recursively(app.path):
                        console.print(
                            f"[yellow]⚠[/yellow] Could not fix permissions for {app.name}"
                        )

                    # Try to change permissions to ensure we can move it
                    progress.update(task, completed=50)
                    try:
                        os.chmod(
                            app.path,
                            stat.S_IRWXU
                            | stat.S_IRGRP
                            | stat.S_IXGRP
                            | stat.S_IROTH
                            | stat.S_IXOTH,
                        )
                    except Exception:
                        pass  # Continue even if permission change fails

                    # Try to change ownership to root
                    progress.update(task, completed=60)
                    try:
                        import subprocess

                        subprocess.run(
                            ["chown", "-R", "root:wheel", str(app.path)],
                            capture_output=True,
                            check=False,
                        )
                    except Exception:
                        pass  # Continue even if ownership change fails

                    # Move the application using copy-then-delete approach for better handling of protected apps
                    progress.update(task, completed=75)
                    move_success = self._move_app_robustly(app.path, destination)

                    if move_success:
                        # Set proper permissions on destination
                        try:
                            os.chmod(
                                destination,
                                stat.S_IRWXU
                                | stat.S_IRGRP
                                | stat.S_IXGRP
                                | stat.S_IROTH
                                | stat.S_IXOTH,
                            )
                        except Exception as e:
                            console.print(
                                f"[yellow]⚠[/yellow] Could not set permissions on destination: {e}"
                            )

                        progress.update(task, completed=100)
                        console.print(f"[green]✓[/green] Moved {app.name}")
                        action_log.log(
                            "move_app_to_volume",
                            result="success",
                            app=app.name,
                            source=str(app.path),
                            dest=str(destination),
                            size_gb=round(app.size_gb, 3),
                        )
                    else:
                        # Move failed, add to failed apps
                        failed_apps.append(app)
                        console.print(
                            f"[red]✗[/red] Failed to move {app.name} with all methods"
                        )
                        action_log.log(
                            "move_app_to_volume",
                            result="failure",
                            app=app.name,
                            source=str(app.path),
                            dest=str(destination),
                            size_gb=round(app.size_gb, 3),
                            reason="move_robust_returned_false",
                        )

                        # Show manual move instructions (this will pause for user input)
                        self._show_manual_move_instructions(app, backup_folder)

                        # Ask user to continue
                        console.print(
                            f"\n[bold]Continue with remaining applications?[/bold]"
                        )
                        if not Confirm.ask("Continue?", default=True):
                            return False, failed_apps

                except (PermissionError, OSError, Exception) as e:
                    console.print(f"[red]✗[/red] Failed to move {app.name}: {e}")
                    failed_apps.append(app)
                    action_log.log(
                        "move_app_to_volume",
                        result="failure",
                        app=app.name,
                        source=str(app.path),
                        dest=str(backup_folder / app.path.name),
                        size_gb=round(app.size_gb, 3),
                        error=str(e),
                    )

                    # Show manual move instructions (this will pause for user input)
                    self._show_manual_move_instructions(app, backup_folder)

                    # Ask user to continue
                    console.print(
                        f"\n[bold]Continue with remaining applications?[/bold]"
                    )
                    if not Confirm.ask("Continue?", default=True):
                        return False, failed_apps

        return len(failed_apps) == 0, failed_apps

    def _remove_app_safely(self, app_path: Path) -> bool:
        """Safely remove an application with better error handling."""
        try:
            import subprocess

            # Use rm -rf which is often faster and more reliable than shutil.rmtree
            result = subprocess.run(
                ["rm", "-rf", str(app_path)],
                capture_output=True,
                text=True,
                timeout=60,  # 60 second timeout
            )
            return result.returncode == 0
        except subprocess.TimeoutExpired:
            console.print(
                f"[red]✗[/red] Timeout removing {app_path.name} (took longer than 60 seconds)"
            )
            return False
        except Exception as e:
            console.print(f"[red]✗[/red] Failed to remove {app_path.name}: {e}")
            return False

    def _show_manual_move_instructions(self, app: AppInfo, backup_folder: Path) -> None:
        """Show instructions for manually moving a problematic application."""
        # Clear any progress output and add visual separation
        console.print("\n" + "=" * 80)
        console.print(f"\n[bold red]⚠ MANUAL MOVE REQUIRED for {app.name}[/bold red]")
        console.print(f"[dim]This application couldn't be moved automatically.[/dim]")
        console.print("\n[bold cyan]📋 STEP-BY-STEP INSTRUCTIONS:[/bold cyan]")
        console.print(f"[bold]1.[/bold] Open Finder")
        console.print(f"[bold]2.[/bold] Navigate to: [cyan]{app.path}[/cyan]")
        console.print(
            f"[bold]3.[/bold] Drag [yellow]{app.name}[/yellow] to: [cyan]{backup_folder}[/cyan]"
        )
        console.print(f"[bold]4.[/bold] Delete the original from /Applications")

        console.print(f"\n[bold cyan]🔧 OR USE TERMINAL COMMAND:[/bold cyan]")
        console.print(f"[dim]sudo mv '{app.path}' '{backup_folder}/'[/dim]")

        console.print(
            f"\n[bold yellow]⏳ WAITING FOR YOU TO COMPLETE THE MANUAL MOVE...[/bold yellow]"
        )
        console.print(
            "[dim]Press Enter when you've finished moving the app manually.[/dim]"
        )
        console.print("=" * 80)

        # Use a more robust input method
        try:
            response = input(
                "\n>>> Press Enter when done (or type 'skip' to continue without this app): "
            ).strip()
            if response.lower() == "skip":
                console.print(
                    f"[yellow]Skipping {app.name} - you can move it manually later.[/yellow]"
                )
                return
        except (EOFError, KeyboardInterrupt):
            console.print(f"\n[yellow]Manual move cancelled for {app.name}[/yellow]")
            return

    def test_app_move(self, app_path: Path) -> bool:
        """Test if an application can be moved by attempting a temporary move."""
        try:
            import tempfile
            import shutil

            # Create a temporary directory
            with tempfile.TemporaryDirectory() as temp_dir:
                temp_dest = Path(temp_dir) / app_path.name

                # Try to move to temp directory
                shutil.move(str(app_path), str(temp_dest))

                # Move it back
                shutil.move(str(temp_dest), str(app_path))

                return True
        except Exception as e:
            console.print(f"[dim]Test move failed: {e}[/dim]")
            return False

    def diagnose_app_protection(self, app_path: Path) -> None:
        """Diagnose what's protecting an application from being moved."""
        console.print(f"\n[bold]Diagnosing protection for {app_path.name}:[/bold]")

        try:
            import subprocess

            # Check extended attributes
            result = subprocess.run(
                ["xattr", "-l", str(app_path)], capture_output=True, text=True
            )
            if result.returncode == 0 and result.stdout.strip():
                console.print(f"[yellow]Extended attributes found:[/yellow]")
                for line in result.stdout.strip().split("\n"):
                    console.print(f"[dim]  {line}[/dim]")
            else:
                console.print(f"[green]No extended attributes[/green]")

            # Check file flags
            result = subprocess.run(
                ["ls", "-lO", str(app_path)], capture_output=True, text=True
            )
            if result.returncode == 0:
                console.print(f"[yellow]File flags:[/yellow]")
                console.print(f"[dim]  {result.stdout.strip()}[/dim]")

            # Check if any processes are using it
            result = subprocess.run(
                ["lsof", str(app_path)], capture_output=True, text=True
            )
            if result.returncode == 0 and result.stdout.strip():
                console.print(f"[red]Processes using this app:[/red]")
                lines = result.stdout.strip().split("\n")[1:]  # Skip header
                for line in lines[:5]:  # Show first 5 processes
                    console.print(f"[dim]  {line}[/dim]")
            else:
                console.print(f"[green]No processes using this app[/green]")

            # Check permissions
            stat_info = app_path.stat()
            console.print(f"[yellow]Permissions:[/yellow]")
            console.print(
                f"[dim]  Owner: {stat_info.st_uid}, Group: {stat_info.st_gid}[/dim]"
            )
            console.print(f"[dim]  Mode: {oct(stat_info.st_mode)}[/dim]")

        except Exception as e:
            console.print(f"[red]Diagnosis failed: {e}[/red]")

    def find_backup_folders(self, volume: Path) -> List[Path]:
        """Find all AppBackup_* folders on a volume."""
        backup_folders = []
        try:
            for item in volume.iterdir():
                if item.is_dir() and item.name.startswith("AppBackup_"):
                    backup_folders.append(item)
        except Exception:
            pass
        return sorted(
            backup_folders, key=lambda x: x.name, reverse=True
        )  # Newest first

    def select_backup_folder(self, volume: Path) -> Optional[Path]:
        """Select a backup folder from a volume."""
        backup_folders = self.find_backup_folders(volume)

        if not backup_folders:
            console.print(f"[red]No backup folders found on {volume.name}[/red]")
            return None

        if len(backup_folders) == 1:
            console.print(
                f"[green]Found backup folder: {backup_folders[0].name}[/green]"
            )
            return backup_folders[0]

        console.print(
            f"\n[bold]Found {len(backup_folders)} backup folders on {volume.name}:[/bold]"
        )
        for i, folder in enumerate(backup_folders, 1):
            # Count apps in each folder
            app_count = len(
                [f for f in folder.iterdir() if f.is_dir() and f.suffix == ".app"]
            )
            console.print(f"{i}. {folder.name} ({app_count} apps)")

        console.print(f"{len(backup_folders) + 1}. Restore ALL backup folders")

        while True:
            try:
                choice = Prompt.ask("Select backup folder (number)", default="1")
                choice_idx = int(choice) - 1
                if 0 <= choice_idx < len(backup_folders):
                    return backup_folders[choice_idx]
                elif choice_idx == len(backup_folders):
                    return "ALL"  # Special marker for restore all
                else:
                    console.print("[red]Invalid selection. Please try again.[/red]")
            except ValueError:
                console.print("[red]Please enter a valid number.[/red]")

    def _calculate_app_hash(self, app_path: Path) -> str:
        """Calculate a hash of the app bundle for verification."""
        try:
            import hashlib

            hash_md5 = hashlib.md5()

            # Hash the Info.plist and executable as a quick integrity check
            info_plist = app_path / "Contents" / "Info.plist"
            if info_plist.exists():
                with open(info_plist, "rb") as f:
                    hash_md5.update(f.read())

            # Also hash the app name and size for additional verification
            hash_md5.update(app_path.name.encode())
            hash_md5.update(str(app_path.stat().st_size).encode())

            return hash_md5.hexdigest()
        except Exception:
            return ""

    def _apps_are_identical(self, source_path: Path, dest_path: Path) -> bool:
        """Check if two app bundles are identical."""
        try:
            if not dest_path.exists():
                return False

            # Quick size check first
            if source_path.stat().st_size != dest_path.stat().st_size:
                return False

            # Check if both have Info.plist
            source_info = source_path / "Contents" / "Info.plist"
            dest_info = dest_path / "Contents" / "Info.plist"

            if not (source_info.exists() and dest_info.exists()):
                return False

            # Compare Info.plist content
            with open(source_info, "rb") as f1, open(dest_info, "rb") as f2:
                return f1.read() == f2.read()

        except Exception:
            return False

    def _check_app_integrity(self, app_path: Path) -> bool:
        """Check if an app bundle has the essential files for restoration."""
        try:
            # Check for essential app bundle structure
            if not app_path.exists():
                return False

            # Check for Info.plist (essential for app bundles)
            info_plist = app_path / "Contents" / "Info.plist"
            if not info_plist.exists():
                console.print(f"[yellow]⚠[/yellow] {app_path.name}: Missing Info.plist")
                return False

            # Check for executable
            executable_name = None
            try:
                import plistlib

                with open(info_plist, "rb") as f:
                    plist = plistlib.load(f)
                    executable_name = plist.get("CFBundleExecutable")
            except Exception:
                pass

            if executable_name:
                executable_path = app_path / "Contents" / "MacOS" / executable_name
                if not executable_path.exists():
                    console.print(
                        f"[yellow]⚠[/yellow] {app_path.name}: Missing executable {executable_name}"
                    )
                    return False

            return True
        except Exception as e:
            console.print(
                f"[yellow]⚠[/yellow] {app_path.name}: Integrity check failed: {e}"
            )
            return False

    def find_recently_modified_apps(self, hours: int = 24) -> List[Path]:
        """Find recently modified apps in /Applications."""
        import time

        cutoff_time = time.time() - (hours * 3600)  # hours to seconds
        recent_apps = []

        try:
            for app_path in self.applications_dir.iterdir():
                if app_path.is_dir() and app_path.suffix == ".app":
                    # Check if the app was modified recently
                    if app_path.stat().st_mtime > cutoff_time:
                        # Filter out symlinks and aliases
                        if not self._is_symlink_or_alias(app_path):
                            recent_apps.append(app_path)
                        else:
                            console.print(
                                f"[yellow]⚠[/yellow] {app_path.name}: App appears to be a symlink or alias - skipping"
                            )
        except Exception as e:
            console.print(f"[yellow]⚠[/yellow] Error scanning /Applications: {e}")

        # Sort by modification time (most recent first)
        recent_apps.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        return recent_apps

    def get_largest_apps(self, top_n: int = 15) -> List[Path]:
        """Get the top N largest apps in /Applications."""
        apps_with_sizes = []

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            console=console,
        ) as progress:
            task = progress.add_task("Scanning applications...", total=None)

            try:
                for app_path in self.applications_dir.iterdir():
                    if app_path.is_dir() and app_path.suffix == ".app":
                        # Skip protected apps
                        if app_path.name in self.protected_apps:
                            console.print(
                                f"[dim]Skipping {app_path.name} (protected)[/dim]"
                            )
                            continue

                        # Filter out symlinks and aliases
                        if self._is_symlink_or_alias(app_path):
                            console.print(
                                f"[dim]Skipping {app_path.name} (symlink/alias)[/dim]"
                            )
                            continue

                        # Create AppInfo which calculates size
                        app_info = AppInfo(app_path)
                        if (
                            app_info.size_gb > 0
                        ):  # Only include apps with measurable size
                            apps_with_sizes.append((app_path, app_info.size_gb))
            except Exception as e:
                console.print(f"[yellow]⚠[/yellow] Error scanning /Applications: {e}")

        # Sort by size (largest first) and take top N
        apps_with_sizes.sort(key=lambda x: x[1], reverse=True)
        return [app for app, _ in apps_with_sizes[:top_n]]

    def find_apps_by_name(
        self, search_name: str, min_ratio: float = 0.4
    ) -> List[Tuple[Path, float]]:
        """Find apps by fuzzy name matching.

        Args:
            search_name: The name to search for (case-insensitive)
            min_ratio: Minimum similarity ratio (0.0 to 1.0) for matches

        Returns:
            List of tuples (app_path, similarity_ratio) sorted by similarity (highest first)
        """
        matches = []
        search_name_lower = search_name.lower()

        try:
            for app_path in self.applications_dir.iterdir():
                if app_path.is_dir() and app_path.suffix == ".app":
                    # Get app name without .app extension
                    app_name = app_path.stem
                    app_name_lower = app_name.lower()

                    # Calculate similarity ratio
                    ratio = difflib.SequenceMatcher(
                        None, search_name_lower, app_name_lower
                    ).ratio()

                    # Also check if search name is contained in app name (or vice versa)
                    if (
                        search_name_lower in app_name_lower
                        or app_name_lower in search_name_lower
                    ):
                        # Boost ratio for substring matches
                        ratio = max(ratio, 0.7)

                    if ratio >= min_ratio:
                        matches.append((app_path, ratio))
        except Exception as e:
            console.print(f"[yellow]⚠[/yellow] Error scanning /Applications: {e}")

        # Sort by similarity ratio (highest first)
        matches.sort(key=lambda x: x[1], reverse=True)
        return matches

    def _check_app_in_use(self, app_path: Path) -> bool:
        """Check if an app is currently in use by any process."""
        try:
            import subprocess

            # Use lsof to check if any process has the app open
            result = subprocess.run(
                ["lsof", str(app_path)], capture_output=True, text=True, timeout=5
            )
            return result.returncode == 0 and result.stdout.strip()
        except Exception:
            return False

    def _move_app_robustly(self, source: Path, destination: Path) -> bool:
        """Move an app using a robust copy-then-delete approach with multiple fallback methods."""
        try:
            # Method 1: Try direct move first (fastest for unprotected apps)
            try:
                shutil.move(str(source), str(destination))
                return True
            except (PermissionError, OSError) as e:
                console.print(f"[dim]Direct move failed: {e}[/dim]")
                console.print("[dim]Trying copy-then-delete approach...[/dim]")

            # Method 2: Copy-then-delete approach
            try:
                # Copy the entire app bundle
                shutil.copytree(str(source), str(destination), symlinks=True)

                # Verify the copy was successful by checking key files
                if self._verify_app_copy(source, destination):
                    # Remove the original
                    shutil.rmtree(str(source))
                    return True
                else:
                    # Copy verification failed, remove the incomplete copy
                    shutil.rmtree(str(destination), ignore_errors=True)
                    raise Exception("Copy verification failed")

            except Exception as e:
                console.print(f"[dim]Copy-then-delete failed: {e}[/dim]")
                console.print("[dim]Trying rsync approach...[/dim]")

            # Method 3: Use rsync (handles permissions and attributes better)
            try:
                import subprocess

                # Use rsync with proper flags for app bundles
                result = subprocess.run(
                    [
                        "rsync",
                        "-av",
                        "--delete",
                        "--progress",
                        f"{source}/",
                        str(destination),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )  # 5 minute timeout

                if result.returncode == 0:
                    # Verify the rsync copy
                    if self._verify_app_copy(source, destination):
                        # Remove the original
                        shutil.rmtree(str(source))
                        return True
                    else:
                        shutil.rmtree(str(destination), ignore_errors=True)
                        raise Exception("rsync copy verification failed")
                else:
                    raise Exception(f"rsync failed: {result.stderr}")

            except Exception as e:
                console.print(f"[dim]rsync approach failed: {e}[/dim]")
                console.print("[dim]Trying manual copy approach...[/dim]")

            # Method 4: Manual copy with extended attribute handling
            try:
                import subprocess

                # Use ditto which preserves extended attributes and permissions
                result = subprocess.run(
                    ["ditto", str(source), str(destination)],
                    capture_output=True,
                    text=True,
                    timeout=300,
                )

                if result.returncode == 0:
                    # Verify the copy
                    if self._verify_app_copy(source, destination):
                        # Remove the original
                        shutil.rmtree(str(source))
                        return True
                    else:
                        shutil.rmtree(str(destination), ignore_errors=True)
                        raise Exception("ditto copy verification failed")
                else:
                    raise Exception(f"ditto failed: {result.stderr}")

            except Exception as e:
                console.print(f"[dim]ditto approach failed: {e}[/dim]")
                raise Exception("All move methods failed")

        except Exception as e:
            console.print(f"[red]All move methods failed for {source.name}: {e}[/red]")
            return False

    def _verify_app_copy(self, source: Path, destination: Path) -> bool:
        """Verify that an app copy was successful by checking key files."""
        try:
            # Check if destination exists
            if not destination.exists():
                return False

            # Check for essential app bundle files
            info_plist_source = source / "Contents" / "Info.plist"
            info_plist_dest = destination / "Contents" / "Info.plist"

            if not (info_plist_source.exists() and info_plist_dest.exists()):
                return False

            # Quick size comparison (should be roughly the same)
            source_size = sum(
                f.stat().st_size for f in source.rglob("*") if f.is_file()
            )
            dest_size = sum(
                f.stat().st_size for f in destination.rglob("*") if f.is_file()
            )

            # Allow for small differences due to metadata
            size_diff = abs(source_size - dest_size)
            if size_diff > source_size * 0.01:  # More than 1% difference
                console.print(
                    f"[yellow]⚠[/yellow] Size difference detected: {size_diff} bytes"
                )
                return False

            return True

        except Exception as e:
            console.print(f"[yellow]⚠[/yellow] Copy verification failed: {e}")
            return False

    def _is_symlink_or_alias(self, app_path: Path) -> bool:
        """Check if an app is a symlink or alias pointing to external drive."""
        try:
            # Check if it's a symlink
            if app_path.is_symlink():
                return True

            # Check if Contents directory exists (essential for valid app bundles)
            contents_dir = app_path / "Contents"
            if not contents_dir.exists():
                return True

            # Check if the app bundle has the expected structure
            info_plist = contents_dir / "Info.plist"
            if not info_plist.exists():
                return True

            # Check if Info.plist has reasonable content
            if info_plist.stat().st_size < 100:
                return True

            return False
        except Exception:
            # If we can't check properly, be conservative and include it
            return False

    def _get_real_app_size(self, app_path: Path) -> float:
        """Get the real size of an app bundle, handling symlinks and aliases."""
        try:
            if self._is_symlink_or_alias(app_path):
                return 0.0  # Symlinks/aliases don't count as real size

            # Calculate actual directory size
            total_size = 0
            for root, dirs, files in os.walk(app_path):
                for file in files:
                    try:
                        file_path = Path(root) / file
                        if file_path.exists() and not file_path.is_symlink():
                            total_size += file_path.stat().st_size
                    except Exception:
                        continue

            return total_size / (1024**3)  # Convert to GB
        except Exception:
            return 0.0

    def _wait_for_app_unlock(self, app_path: Path, max_wait: int = 30) -> bool:
        """Wait for an app to become unlocked, with progress indication."""
        console.print(f"[dim]Checking if {app_path.stem} is in use...[/dim]")

        for attempt in range(max_wait):
            if not self._check_app_in_use(app_path):
                if attempt > 0:
                    console.print(f"[green]✓[/green] {app_path.stem} is now available")
                return True

            if attempt == 0:
                console.print(f"[yellow]⚠[/yellow] {app_path.stem} is currently in use")
                console.print(
                    "[dim]This is common after copying files - macOS may be indexing or scanning them[/dim]"
                )
                console.print("[dim]Waiting for the app to become available...[/dim]")

            # Show progress dots
            dots = "." * ((attempt % 3) + 1)
            console.print(
                f"[dim]Waiting{dots} ({attempt + 1}/{max_wait})[/dim]", end="\r"
            )

            import time

            time.sleep(1)

        console.print(
            f"\n[yellow]⚠[/yellow] {app_path.stem} is still in use after {max_wait} seconds"
        )
        return False

    def fix_permissions_for_apps(self, apps: List[Path]) -> bool:
        """Fix permissions and attributes for a list of apps."""
        if not apps:
            console.print("[yellow]No applications to fix permissions for[/yellow]")
            return True

        console.print(
            f"\n[bold]Fixing permissions for {len(apps)} applications...[/bold]"
        )

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:

            for app_path in apps:
                task = progress.add_task(f"Fixing {app_path.stem}...", total=100)

                try:
                    # Wait for app to be unlocked if it's in use
                    progress.update(task, completed=10)
                    if not self._wait_for_app_unlock(app_path):
                        console.print(
                            f"[yellow]⚠[/yellow] Skipping {app_path.stem} - still in use"
                        )
                        progress.update(task, completed=100)
                        continue

                    # Set correct permissions
                    progress.update(task, completed=25)
                    try:
                        os.chmod(
                            app_path,
                            stat.S_IRWXU
                            | stat.S_IRGRP
                            | stat.S_IXGRP
                            | stat.S_IROTH
                            | stat.S_IXOTH,
                        )
                    except Exception as e:
                        console.print(
                            f"[yellow]⚠[/yellow] Could not set permissions for {app_path.stem}: {e}"
                        )

                    # Remove extended attributes
                    progress.update(task, completed=50)
                    self._remove_extended_attributes(app_path)

                    # Fix permissions recursively
                    progress.update(task, completed=75)
                    self._fix_permissions_recursively(app_path)

                    progress.update(task, completed=100)
                    console.print(
                        f"[green]✓[/green] Fixed permissions for {app_path.stem}"
                    )
                    action_log.log(
                        "fix_permissions",
                        result="success",
                        app=app_path.stem,
                        path=str(app_path),
                    )

                except Exception as e:
                    console.print(
                        f"[yellow]⚠[/yellow] Could not fix permissions for {app_path.stem}: {e}"
                    )
                    progress.update(task, completed=100)
                    action_log.log(
                        "fix_permissions",
                        result="failure",
                        app=app_path.stem,
                        path=str(app_path),
                        error=str(e),
                    )

        return True

    def diagnose_and_fix_incomplete_copies(self, apps: List[Path]) -> List[Path]:
        """Diagnose apps that appear to be incomplete copies and provide fix instructions."""
        problematic_apps = []
        fix_instructions = []

        for app_path in apps:
            if self._is_symlink_or_alias(app_path):
                problematic_apps.append(app_path)
                fix_instructions.append(f"rm -rf '{app_path}'")
                continue

            # Check if the app has reasonable size
            real_size = self._get_real_app_size(app_path)
            if real_size < 0.1:  # Less than 100MB is suspicious for most apps
                problematic_apps.append(app_path)
                fix_instructions.append(f"rm -rf '{app_path}'")
                continue

        if problematic_apps:
            console.print(
                f"\n[yellow]⚠[/yellow] Found {len(problematic_apps)} apps that appear to be incomplete copies:"
            )
            for app in problematic_apps:
                console.print(f"  - {app.name}")

            console.print(
                f"\n[bold]These apps need to be removed and re-copied properly.[/bold]"
            )
            console.print(
                f"[dim]Run these commands to clean up the incomplete copies:[/dim]"
            )
            for instruction in fix_instructions:
                console.print(f"[dim]  {instruction}[/dim]")

            console.print(f"\n[bold]Then re-copy the apps using rsync:[/bold]")
            console.print(
                f"[dim]rsync -av --progress '/Volumes/rPi_1T/hide-from-script-AppBackup_20250918_125950/' '/Applications/'[/dim]"
            )

            if Confirm.ask("Do you want to remove the incomplete copies now?"):
                for app in problematic_apps:
                    try:
                        import shutil

                        shutil.rmtree(app)
                        console.print(f"[green]✓[/green] Removed {app.name}")
                    except Exception as e:
                        console.print(f"[red]✗[/red] Failed to remove {app.name}: {e}")

                console.print(
                    f"\n[yellow]Now re-copy the apps using rsync and run the script again.[/yellow]"
                )
                return []

        return apps

    def restore_apps_from_backup(self, backup_folder: Path) -> bool:
        """Restore applications from backup folder to /Applications."""
        if not backup_folder.exists():
            console.print(
                f"[yellow]⚠[/yellow] Backup folder not found: {backup_folder}"
            )
            console.print(
                "[bold]Smart restore mode: Looking for recently copied applications...[/bold]"
            )

            # Find recently modified apps (within last 24 hours)
            recent_apps = self.find_recently_modified_apps(hours=24)

            if not recent_apps:
                console.print(
                    "[yellow]No recently modified applications found in /Applications[/yellow]"
                )
                console.print(
                    "[dim]If you manually copied apps, they may be older than 24 hours[/dim]"
                )
                return False

            # Filter to only valid app bundles
            valid_recent_apps = []
            for app in recent_apps:
                if self._check_app_integrity(app):
                    valid_recent_apps.append(app)
                else:
                    console.print(
                        f"[yellow]⚠[/yellow] {app.name}: App bundle is corrupted or incomplete"
                    )

            if not valid_recent_apps:
                console.print(
                    "[red]No valid recently modified applications found[/red]"
                )
                return False

            console.print(
                f"\n[bold]Found {len(valid_recent_apps)} recently modified applications:[/bold]"
            )

            # Display what will be processed
            self.display_apps_table(
                [AppInfo(app) for app in valid_recent_apps],
                "Recently Modified Applications",
            )

            if not Confirm.ask(
                "Do you want to fix permissions for these applications?"
            ):
                console.print("Permission fix cancelled.")
                return False

            # Fix permissions for the recently modified apps
            return self.fix_permissions_for_apps(valid_recent_apps)

        apps_to_restore = [
            f for f in backup_folder.iterdir() if f.is_dir() and f.suffix == ".app"
        ]

        if not apps_to_restore:
            console.print("[red]No applications found in backup folder[/red]")
            return False

        # Check app integrity before attempting restore
        valid_apps = []
        for app in apps_to_restore:
            if self._check_app_integrity(app):
                valid_apps.append(app)
            else:
                console.print(
                    f"[red]✗[/red] {app.name}: App bundle is corrupted or incomplete"
                )

        if not valid_apps:
            console.print("[red]No valid applications found to restore[/red]")
            return False

        console.print(
            f"\n[bold]Found {len(valid_apps)} valid applications to restore[/bold]"
        )
        if len(valid_apps) < len(apps_to_restore):
            console.print(
                f"[yellow]⚠[/yellow] {len(apps_to_restore) - len(valid_apps)} applications were skipped due to corruption"
            )

        # Display what will be restored
        self.display_apps_table(
            [AppInfo(app) for app in valid_apps], "Applications to Restore"
        )

        if not Confirm.ask("Do you want to restore these applications?"):
            console.print("Restore cancelled.")
            return False

        # Pre-process apps to handle confirmations outside of progress bar
        apps_to_process = []
        for app_path in valid_apps:
            destination = self.applications_dir / app_path.name

            # Check if source exists
            if not app_path.exists():
                console.print(
                    f"[yellow]⚠[/yellow] {app_path.stem} not found in backup, skipping..."
                )
                continue

            # Check if destination already exists
            if destination.exists():
                console.print(
                    f"[yellow]⚠[/yellow] {app_path.stem} already exists in /Applications"
                )

                # Check if apps are identical
                if self._apps_are_identical(app_path, destination):
                    console.print(
                        f"[green]✓[/green] {app_path.stem} is already identical - skipping restore"
                    )
                    continue

                # Ask for confirmation to overwrite
                if not Confirm.ask(f"Overwrite existing {app_path.stem}?"):
                    console.print(f"[dim]Skipping {app_path.stem}[/dim]")
                    continue

            apps_to_process.append(app_path)

        if not apps_to_process:
            console.print(
                "[yellow]No applications to restore after processing[/yellow]"
            )
            return True

        console.print(
            f"\n[bold]Restoring {len(apps_to_process)} applications...[/bold]"
        )

        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:

            for app_path in apps_to_process:
                task = progress.add_task(f"Restoring {app_path.stem}...", total=100)

                try:
                    destination = self.applications_dir / app_path.name

                    # Remove existing app if it exists (we already confirmed above)
                    if destination.exists():
                        console.print(
                            f"[dim]Removing existing {app_path.stem}...[/dim]"
                        )
                        progress.update(task, completed=25)
                        if not self._remove_app_safely(destination):
                            console.print(f"[dim]Skipping {app_path.stem}[/dim]")
                            progress.update(task, completed=100)
                            continue
                        console.print(
                            f"[green]✓[/green] Removed existing {app_path.stem}"
                        )

                    # Try to move the application back
                    progress.update(task, completed=50)
                    move_success = False
                    try:
                        shutil.move(str(app_path), str(destination))
                        move_success = True
                    except Exception as e:
                        console.print(
                            f"[red]✗[/red] Failed to move {app_path.stem}: {e}"
                        )
                        console.print(
                            f"[yellow]⚠[/yellow] Please manually copy {app_path.stem} to /Applications"
                        )
                        console.print(
                            f"[dim]You can drag and drop the app from the external drive to /Applications[/dim]"
                        )

                        # Wait for user to manually copy
                        if not Confirm.ask(
                            f"Have you manually copied {app_path.stem} to /Applications?"
                        ):
                            console.print(f"[dim]Skipping {app_path.stem}[/dim]")
                            progress.update(task, completed=100)
                            continue

                        # Verify the manual copy worked
                        if not destination.exists():
                            console.print(
                                f"[red]✗[/red] {app_path.stem} not found in /Applications after manual copy"
                            )
                            progress.update(task, completed=100)
                            continue

                        move_success = True

                    # Set correct permissions
                    progress.update(task, completed=75)
                    try:
                        os.chmod(
                            destination,
                            stat.S_IRWXU
                            | stat.S_IRGRP
                            | stat.S_IXGRP
                            | stat.S_IROTH
                            | stat.S_IXOTH,
                        )
                    except Exception as e:
                        console.print(
                            f"[yellow]⚠[/yellow] Could not set permissions for {app_path.stem}: {e}"
                        )

                    progress.update(task, completed=100)
                    console.print(f"[green]✓[/green] Restored {app_path.stem}")
                    action_log.log(
                        "restore_from_backup_folder",
                        result="success",
                        app=app_path.stem,
                        source=str(app_path),
                        dest=str(destination),
                    )

                    # Only offer to remove backup copy if the app is actually in /Applications
                    if destination.exists():
                        # Ask if user wants to remove the backup copy
                        if Confirm.ask(
                            f"Remove backup copy of {app_path.stem} from external drive?"
                        ):
                            try:
                                shutil.rmtree(app_path)
                                console.print(
                                    f"[dim]Removed backup copy of {app_path.stem}[/dim]"
                                )
                            except Exception as e:
                                console.print(
                                    f"[yellow]⚠[/yellow] Could not remove backup copy: {e}"
                                )
                    else:
                        console.print(
                            f"[yellow]⚠[/yellow] {app_path.stem} not found in /Applications - keeping backup copy"
                        )

                except FileNotFoundError as e:
                    console.print(
                        f"[yellow]⚠[/yellow] {app_path.stem}: Some files missing ({e}), but continuing..."
                    )
                    progress.update(task, completed=100)
                    continue
                except PermissionError as e:
                    console.print(
                        f"[red]✗[/red] Failed to restore {app_path.stem}: Permission denied"
                    )
                    console.print(
                        f"[dim]Try running with sudo or check file permissions[/dim]"
                    )
                    return False
                except Exception as e:
                    console.print(
                        f"[red]✗[/red] Failed to restore {app_path.stem}: {e}"
                    )
                    console.print(
                        f"[dim]Continuing with remaining applications...[/dim]"
                    )
                    progress.update(task, completed=100)
                    continue

        # Check if any apps were successfully restored
        restored_count = 0
        for app_path in apps_to_process:
            destination = self.applications_dir / app_path.name
            if destination.exists():
                restored_count += 1

        if restored_count == 0:
            console.print("[red]No applications were successfully restored[/red]")
            return False
        elif restored_count < len(apps_to_process):
            console.print(
                f"[yellow]Successfully restored {restored_count}/{len(apps_to_process)} applications[/yellow]"
            )
        else:
            console.print(
                f"[green]✓[/green] Successfully restored all {restored_count} applications"
            )

        return True

    def restore_all_backups_from_volume(self, volume: Path) -> bool:
        """Restore all backup folders from a volume."""
        backup_folders = self.find_backup_folders(volume)

        if not backup_folders:
            console.print(f"[red]No backup folders found on {volume.name}[/red]")
            return False

        console.print(
            f"\n[bold]Found {len(backup_folders)} backup folders to restore:[/bold]"
        )
        for folder in backup_folders:
            app_count = len(
                [f for f in folder.iterdir() if f.is_dir() and f.suffix == ".app"]
            )
            console.print(f"  • {folder.name} ({app_count} apps)")

        if not Confirm.ask(f"Restore all {len(backup_folders)} backup folders?"):
            console.print("Restore cancelled.")
            return False

        success_count = 0
        for backup_folder in backup_folders:
            console.print(f"\n[bold]Restoring from {backup_folder.name}...[/bold]")
            if self.restore_apps_from_backup(backup_folder):
                success_count += 1
            else:
                console.print(
                    f"[yellow]Failed to restore from {backup_folder.name}[/yellow]"
                )

        console.print(
            f"\n[bold green]✓ Successfully restored {success_count}/{len(backup_folders)} backup folders[/bold green]"
        )
        return success_count > 0


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Free up space on macOS by moving large applications to removable drives",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  sudo python free-up-space-macos.py                    # Interactive mode - specify target free space
  sudo python free-up-space-macos.py --restore /Volumes/MyDrive/AppBackup_20231201_143022  # Restore specific backup
  sudo python free-up-space-macos.py --restore          # Interactive restore - select volume and backup folder
  sudo python free-up-space-macos.py --fix-permissions  # Fix permissions for recently copied apps (smart restore)
  sudo python free-up-space-macos.py --fix-permissions-any gimp  # Find and fix permissions for GIMP.app
  sudo python free-up-space-macos.py --restore-app "Google Chrome" GIMP  # Restore apps from latest Time Machine backup containing each
  sudo python free-up-space-macos.py --restore-app-file apps-to-restore.txt -y  # Batch restore from file (one app name per line, # for comments)

The script will calculate how much space to free up based on your target free space goal.
Perfect for OS upgrades that require specific amounts of free space.

Smart Restore Mode:
  If you manually copy apps to /Applications and then delete the backup folder,
  use --fix-permissions to automatically detect and fix permissions for recently copied apps.

Time Machine Restore:
  --restore-app finds the newest TM backup containing each app and uses
  `tmutil restore` into a staging directory before replacing an app. Requires
  the Time Machine drive to be mounted and the terminal to have Full Disk
  Access (System Settings → Privacy & Security → Full Disk Access).
        """,
    )

    parser.add_argument(
        "--restore",
        type=str,
        nargs="?",
        const="",
        help="Restore applications from backup folder (no argument for interactive selection)",
    )

    parser.add_argument(
        "--fix-permissions",
        action="store_true",
        help="Fix permissions for recently modified applications in /Applications (smart restore mode)",
    )

    parser.add_argument(
        "--fix-permissions-choose",
        type=int,
        metavar="N",
        help="Show top N largest apps and ask how many to fix permissions for (default: 15)",
    )

    parser.add_argument(
        "--fix-permissions-any",
        type=str,
        metavar="NAME",
        help="Find app by fuzzy name match and fix permissions (e.g., 'gimp' finds GIMP.app)",
    )

    parser.add_argument(
        "--use-external-drive",
        action="store_true",
        help="Force using external drive method (skip Time Machine check)",
    )

    parser.add_argument(
        "--restore-from-tm",
        action="store_true",
        help="Interactive Time Machine restoration guide",
    )

    parser.add_argument(
        "--check-tm-status",
        action="store_true",
        help="Check Time Machine availability and status",
    )

    parser.add_argument(
        "--restore-app",
        type=str,
        nargs="+",
        metavar="NAME",
        help="Restore one or more apps from the latest Time Machine backup containing each "
        "(e.g. --restore-app 'Google Chrome' GIMP). The .app suffix is added automatically.",
    )

    parser.add_argument(
        "--restore-app-file",
        type=str,
        metavar="FILE",
        help="Path to a text file with one app name per line to restore from Time Machine. "
        "Blank lines and lines starting with '#' are ignored. Can be combined with --restore-app.",
    )

    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip confirmation prompts (used with --restore-app / --restore-app-file)",
    )

    args = parser.parse_args()
    # Help and argument errors do not require elevated privileges.
    check_root_privileges()

    action_log.log(
        "session_start",
        result="started",
        argv=sys.argv[1:],
        pid=os.getpid(),
        cwd=str(Path.cwd()),
    )

    # Display welcome banner
    console.print(
        Panel.fit(
            "[bold blue]Free Up Space macOS[/bold blue]\n"
            "Move large applications to removable drives to free up space",
            border_style="blue",
        )
    )

    manager = SpaceManager()

    # Handle restore mode
    if args.restore is not None:
        if args.restore and args.restore.strip():
            # Specific backup folder provided
            backup_path = Path(args.restore)
            console.print(f"[bold]Restore mode: {backup_path}[/bold]")
            action_log.log(
                "restore_from_backup_folder",
                result="started",
                backup_folder=str(backup_path),
            )

            if manager.restore_apps_from_backup(backup_path):
                console.print(
                    "\n[bold green]✓ Restore completed successfully![/bold green]"
                )
                action_log.log(
                    "restore_from_backup_folder",
                    result="completed",
                    backup_folder=str(backup_path),
                )
            else:
                console.print("\n[bold red]✗ Restore failed![/bold red]")
                action_log.log(
                    "restore_from_backup_folder",
                    result="failure",
                    backup_folder=str(backup_path),
                )
                sys.exit(1)
        else:
            # No backup folder provided - interactive restore
            console.print("[bold]Interactive restore mode[/bold]")
            action_log.log("restore_interactive", result="started")
            console.print("Select a volume to restore from:")

            volume_selection = manager.select_volume()
            if not volume_selection:
                console.print("No volume selected. Restore cancelled.")
                return

            volume, _ = volume_selection  # Ignore existing_folder for restore mode

            # Select backup folder
            backup_selection = manager.select_backup_folder(volume)
            if not backup_selection:
                console.print("No backup folder selected.")
                console.print(
                    "[bold]Smart restore mode: Looking for recently copied applications...[/bold]"
                )
                console.print(
                    "[dim]Note: If apps appear 'in use', this is normal after copying - macOS may be indexing or scanning them[/dim]"
                )

                # Find recently modified apps (within last 2 hours)
                recent_apps = manager.find_recently_modified_apps(hours=2)

                if not recent_apps:
                    console.print(
                        "[yellow]No recently modified applications found in /Applications (last 2 hours)[/yellow]"
                    )
                    console.print(
                        "[dim]If you manually copied apps, they may be older than 2 hours[/dim]"
                    )
                    return

                # Filter to only valid app bundles
                valid_recent_apps = []
                for app in recent_apps:
                    if manager._check_app_integrity(app):
                        valid_recent_apps.append(app)
                    else:
                        console.print(
                            f"[yellow]⚠[/yellow] {app.name}: App bundle is corrupted or incomplete"
                        )

                if not valid_recent_apps:
                    console.print(
                        "[red]No valid recently modified applications found[/red]"
                    )
                    return

                # Diagnose and fix incomplete copies
                valid_recent_apps = manager.diagnose_and_fix_incomplete_copies(
                    valid_recent_apps
                )

                if not valid_recent_apps:
                    console.print(
                        "[yellow]No valid applications to process after cleanup[/yellow]"
                    )
                    return

                console.print(
                    f"\n[bold]Found {len(valid_recent_apps)} recently modified applications:[/bold]"
                )

                # Display what will be processed
                manager.display_apps_table(
                    [AppInfo(app) for app in valid_recent_apps],
                    "Recently Modified Applications (last 2 hours)",
                )

                if not Confirm.ask(
                    "Do you want to fix permissions for these applications?"
                ):
                    console.print("Permission fix cancelled.")
                    return

                # Fix permissions for the recently modified apps
                if manager.fix_permissions_for_apps(valid_recent_apps):
                    console.print(
                        "\n[bold green]✓ Permission fix completed successfully![/bold green]"
                    )
                else:
                    console.print("\n[bold red]✗ Permission fix failed![/bold red]")
                    sys.exit(1)
                return

            if backup_selection == "ALL":
                # Restore all backup folders
                if manager.restore_all_backups_from_volume(volume):
                    console.print(
                        "\n[bold green]✓ All restores completed successfully![/bold green]"
                    )
                else:
                    console.print("\n[bold red]✗ Some restores failed![/bold red]")
                    sys.exit(1)
            else:
                # Restore single backup folder
                if manager.restore_apps_from_backup(backup_selection):
                    console.print(
                        "\n[bold green]✓ Restore completed successfully![/bold green]"
                    )
                else:
                    console.print("\n[bold red]✗ Restore failed![/bold red]")
                    sys.exit(1)
        return

    # Handle fix-permissions-any mode (fuzzy name matching)
    if args.fix_permissions_any:
        console.print(
            f"[bold]Searching for applications matching '{args.fix_permissions_any}'...[/bold]"
        )
        action_log.log(
            "fix_permissions_any",
            result="started",
            query=args.fix_permissions_any,
        )

        matches = manager.find_apps_by_name(args.fix_permissions_any)

        if not matches:
            console.print(
                f"[red]No applications found matching '{args.fix_permissions_any}'[/red]"
            )
            return

        # If only one match and it's a very good match (ratio > 0.8), use it directly
        if len(matches) == 1 and matches[0][1] > 0.8:
            app_path = matches[0][0]
            console.print(f"\n[bold]Found: {app_path.name}[/bold]")

            if not Confirm.ask(f"Fix permissions for {app_path.name}?"):
                console.print("Permission fix cancelled.")
                return

            if not manager._check_app_integrity(app_path):
                console.print(
                    f"[red]{app_path.name}: App bundle is corrupted or incomplete[/red]"
                )
                return

            if manager.fix_permissions_for_apps([app_path]):
                console.print(
                    "\n[bold green]✓ Permission fix completed successfully![/bold green]"
                )
            else:
                console.print("\n[bold red]✗ Permission fix failed![/bold red]")
                sys.exit(1)
            return

        # Multiple matches or lower confidence - show disambiguation
        console.print(f"\n[bold]Found {len(matches)} matching application(s):[/bold]")

        # Display matches with similarity scores
        table = Table(
            title="Matching Applications", show_header=True, header_style="bold cyan"
        )
        table.add_column("#", style="dim", width=4)
        table.add_column("Application", style="cyan")
        table.add_column("Path", style="dim")
        table.add_column("Match", style="green")

        for idx, (app_path, ratio) in enumerate(matches[:10], 1):  # Show top 10
            match_pct = f"{ratio * 100:.0f}%"
            table.add_row(str(idx), app_path.stem, str(app_path), match_pct)

        console.print(table)

        if len(matches) > 10:
            console.print(f"[dim]... and {len(matches) - 10} more matches[/dim]")

        # Ask user to select
        if len(matches) == 1:
            selected_idx = 0
            selected_app = matches[0][0]
        else:
            while True:
                try:
                    choice_str = Prompt.ask(
                        f"Select application to fix (1-{min(len(matches), 10)})",
                        default="1",
                    )
                    choice = int(choice_str)
                    if 1 <= choice <= min(len(matches), 10):
                        selected_idx = choice - 1
                        selected_app = matches[selected_idx][0]
                        break
                    else:
                        console.print(
                            f"[red]Please enter a number between 1 and {min(len(matches), 10)}[/red]"
                        )
                except ValueError:
                    console.print("[red]Please enter a valid number[/red]")

        console.print(f"\n[bold]Selected: {selected_app.name}[/bold]")

        if not Confirm.ask(f"Fix permissions for {selected_app.name}?"):
            console.print("Permission fix cancelled.")
            return

        if not manager._check_app_integrity(selected_app):
            console.print(
                f"[red]{selected_app.name}: App bundle is corrupted or incomplete[/red]"
            )
            return

        if manager.fix_permissions_for_apps([selected_app]):
            console.print(
                "\n[bold green]✓ Permission fix completed successfully![/bold green]"
            )
        else:
            console.print("\n[bold red]✗ Permission fix failed![/bold red]")
            sys.exit(1)
        return

    # Handle fix-permissions mode
    if args.fix_permissions or args.fix_permissions_choose is not None:
        console.print(
            "[bold]Smart restore mode: Fixing permissions for applications[/bold]"
        )
        console.print(
            "[dim]Note: If apps appear 'in use', this is normal after copying - macOS may be indexing or scanning them[/dim]"
        )
        action_log.log(
            "fix_permissions_mode",
            result="started",
            fix_permissions_choose=args.fix_permissions_choose,
        )

        valid_apps_to_fix = []

        if args.fix_permissions_choose is not None:
            # Show top N largest apps and ask how many to fix
            top_n = (
                args.fix_permissions_choose if args.fix_permissions_choose > 0 else 15
            )
            console.print(f"\n[bold]Finding top {top_n} largest applications...[/bold]")
            largest_apps = manager.get_largest_apps(top_n=top_n)

            if not largest_apps:
                console.print("[red]No applications found in /Applications[/red]")
                return

            # Filter to only valid app bundles
            for app in largest_apps:
                if manager._check_app_integrity(app):
                    valid_apps_to_fix.append(app)
                else:
                    console.print(
                        f"[yellow]⚠[/yellow] {app.name}: App bundle is corrupted or incomplete"
                    )

            if not valid_apps_to_fix:
                console.print("[red]No valid applications found[/red]")
                return

            console.print(
                f"\n[bold]Top {len(valid_apps_to_fix)} largest applications:[/bold]"
            )

            # Display the apps with numbering
            manager.display_apps_table(
                [AppInfo(app) for app in valid_apps_to_fix],
                "Largest Applications",
                numbered=True,
            )

            # Ask how many to fix
            while True:
                try:
                    count_str = Prompt.ask(
                        f"How many apps to fix permissions for? (1-{len(valid_apps_to_fix)})",
                        default=str(min(12, len(valid_apps_to_fix))),
                    )
                    count = int(count_str)
                    if 1 <= count <= len(valid_apps_to_fix):
                        valid_apps_to_fix = valid_apps_to_fix[:count]
                        break
                    else:
                        console.print(
                            f"[red]Please enter a number between 1 and {len(valid_apps_to_fix)}[/red]"
                        )
                except ValueError:
                    console.print("[red]Please enter a valid number[/red]")

        else:
            # Original behavior: find recently modified apps
            console.print(
                "[dim]Looking for recently copied applications (last 24 hours)...[/dim]"
            )
            recent_apps = manager.find_recently_modified_apps(hours=24)

            if not recent_apps:
                # No recent apps found, fall back to showing largest apps
                console.print(
                    "[yellow]No recently modified applications found in /Applications[/yellow]"
                )
                console.print(
                    "[dim]Showing top 15 largest applications instead...[/dim]"
                )

                largest_apps = manager.get_largest_apps(top_n=15)

                if not largest_apps:
                    console.print("[red]No applications found in /Applications[/red]")
                    return

                # Filter to only valid app bundles
                for app in largest_apps:
                    if manager._check_app_integrity(app):
                        valid_apps_to_fix.append(app)
                    else:
                        console.print(
                            f"[yellow]⚠[/yellow] {app.name}: App bundle is corrupted or incomplete"
                        )

                if not valid_apps_to_fix:
                    console.print("[red]No valid applications found[/red]")
                    return

                console.print(
                    f"\n[bold]Top {len(valid_apps_to_fix)} largest applications:[/bold]"
                )

                # Display the apps with numbering
                manager.display_apps_table(
                    [AppInfo(app) for app in valid_apps_to_fix],
                    "Largest Applications",
                    numbered=True,
                )

                # Ask how many to fix
                while True:
                    try:
                        count_str = Prompt.ask(
                            f"How many apps to fix permissions for? (1-{len(valid_apps_to_fix)})",
                            default=str(min(12, len(valid_apps_to_fix))),
                        )
                        count = int(count_str)
                        if 1 <= count <= len(valid_apps_to_fix):
                            valid_apps_to_fix = valid_apps_to_fix[:count]
                            break
                        else:
                            console.print(
                                f"[red]Please enter a number between 1 and {len(valid_apps_to_fix)}[/red]"
                            )
                    except ValueError:
                        console.print("[red]Please enter a valid number[/red]")

            else:
                # Found recent apps, use them
                for app in recent_apps:
                    if manager._check_app_integrity(app):
                        valid_apps_to_fix.append(app)
                    else:
                        console.print(
                            f"[yellow]⚠[/yellow] {app.name}: App bundle is corrupted or incomplete"
                        )

                if not valid_apps_to_fix:
                    console.print(
                        "[red]No valid recently modified applications found[/red]"
                    )
                    return

                console.print(
                    f"\n[bold]Found {len(valid_apps_to_fix)} recently modified applications:[/bold]"
                )

                # Display what will be processed
                manager.display_apps_table(
                    [AppInfo(app) for app in valid_apps_to_fix],
                    "Recently Modified Applications",
                )

        # Fix permissions for the selected apps (no confirmation needed since user already chose count)
        console.print(
            f"\n[bold]Fixing permissions for {len(valid_apps_to_fix)} application(s)...[/bold]"
        )
        if manager.fix_permissions_for_apps(valid_apps_to_fix):
            console.print(
                "\n[bold green]✓ Permission fix completed successfully![/bold green]"
            )
        else:
            console.print("\n[bold red]✗ Permission fix failed![/bold red]")
            sys.exit(1)
        return

    # Handle Time Machine status check
    if args.check_tm_status:
        console.print("\n[bold]Checking Time Machine status...[/bold]\n")

        if manager.tm_strategy.check_availability():
            console.print("[green]✓ Time Machine is available[/green]")

            tm_volume = manager.tm_strategy.find_backup_volume()
            if tm_volume:
                console.print(f"[green]✓ Backup volume: {tm_volume}[/green]")

            last_backup = manager.tm_strategy.get_last_backup_time()
            if last_backup:
                console.print(
                    f"[green]✓ Last backup: {last_backup.strftime('%Y-%m-%d %H:%M:%S')}[/green]"
                )
            else:
                console.print("[yellow]⚠ Could not determine last backup time[/yellow]")
            action_log.log(
                "check_tm_status",
                result="success",
                tm_volume=str(tm_volume) if tm_volume else None,
                last_backup=last_backup.isoformat() if last_backup else None,
            )
        else:
            console.print("[red]✗ Time Machine is not available[/red]")
            console.print(
                "[dim]Time Machine may not be configured or accessible.[/dim]"
            )
            action_log.log("check_tm_status", result="failure")

        return

    # Handle Time Machine restoration
    if args.restore_from_tm:
        console.print("\n[bold]Time Machine Restoration Guide[/bold]\n")
        action_log.log("restore_from_tm_guide", result="completed")
        manager.tm_strategy.guide_restoration()
        return

    # Programmatic Time Machine restore (--restore-app / --restore-app-file)
    if args.restore_app or args.restore_app_file:
        app_names: List[str] = []

        if args.restore_app_file:
            file_path = Path(args.restore_app_file)
            if not file_path.exists():
                console.print(f"[red]✗ File not found: {file_path}[/red]")
                action_log.log(
                    "restore_app_batch",
                    result="failure",
                    reason="file_not_found",
                    file=str(file_path),
                )
                sys.exit(1)
            try:
                for line in file_path.read_text().splitlines():
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        app_names.append(stripped)
            except Exception as e:
                console.print(f"[red]✗ Could not read {file_path}: {e}[/red]")
                action_log.log(
                    "restore_app_batch",
                    result="failure",
                    reason="read_error",
                    file=str(file_path),
                    error=str(e),
                )
                sys.exit(1)

        if args.restore_app:
            app_names.extend(args.restore_app)

        if not app_names:
            console.print("[yellow]No app names provided to restore[/yellow]")
            action_log.log(
                "restore_app_batch", result="failure", reason="no_app_names"
            )
            sys.exit(1)

        if not manager.tm_strategy.check_availability():
            console.print("[red]✗ Time Machine is not available[/red]")
            console.print(
                "[dim]Make sure your Time Machine drive is mounted and "
                "configured (`tmutil destinationinfo`).[/dim]"
            )
            action_log.log(
                "restore_app_batch", result="failure", reason="tm_unavailable"
            )
            sys.exit(1)

        console.print(
            f"\n[bold]Restoring {len(app_names)} application(s) from Time Machine[/bold]"
        )
        action_log.log(
            "restore_app_batch",
            result="started",
            apps=app_names,
            source_file=str(args.restore_app_file) if args.restore_app_file else None,
        )
        success_count, failed = manager.tm_strategy.restore_apps_from_tm(
            app_names, assume_yes=args.yes
        )
        action_log.log(
            "restore_app_batch",
            result="completed" if not failed else "partial_failure",
            requested=len(app_names),
            succeeded=success_count,
            failed=failed,
        )
        sys.exit(0 if not failed else 1)

    # Interactive mode
    action_log.log("interactive_mode", result="started")
    try:
        # Check Time Machine availability (unless --use-external-drive is specified)
        use_time_machine = False
        if not args.use_external_drive:
            console.print("\n[bold]🔍 Checking Time Machine availability...[/bold]")
            if manager.tm_strategy.check_availability():
                console.print("[green]✓ Time Machine is active[/green]")

                tm_volume = manager.tm_strategy.find_backup_volume()
                if tm_volume:
                    console.print(f"[green]✓ Backup destination: {tm_volume}[/green]")

                last_backup = manager.tm_strategy.get_last_backup_time()
                if last_backup:
                    import time

                    hours_ago = (datetime.now() - last_backup).total_seconds() / 3600
                    if hours_ago < 24:
                        console.print(
                            f"[green]✓ Last backup: {int(hours_ago)} hours ago[/green]"
                        )
                    else:
                        days_ago = int(hours_ago / 24)
                        console.print(
                            f"[yellow]⚠ Last backup: {days_ago} days ago[/yellow]"
                        )

                console.print("\n[bold cyan]Time Machine Detected![/bold cyan]")
                console.print(
                    "[dim]You can delete apps and restore them from Time Machine later."
                )
                console.print(
                    "[dim]This is safer than copying to external drives (no corruption, correct permissions).[/dim]\n"
                )

                use_time_machine = Confirm.ask(
                    "Use Time Machine method (recommended)?", default=True
                )
            else:
                console.print("[yellow]⚠ Time Machine not available[/yellow]")
                console.print("[dim]Falling back to external drive method...[/dim]\n")

        # Get current free space and show it
        current_free = manager.get_current_free_space()
        console.print(f"\n[bold]Current free space: {current_free:.2f} GB[/bold]")

        # Get target free space
        target_free_gb = float(
            Prompt.ask("How many GB of free space do you want total?", default="20.0")
        )

        # Calculate space needed
        space_to_free = manager.calculate_space_to_free(target_free_gb)

        if space_to_free <= 0:
            console.print(
                f"\n[green]✓ You already have {current_free:.2f} GB free space![/green]"
            )
            console.print(
                f"[green]Target: {target_free_gb} GB - No action needed.[/green]"
            )
            return

        console.print(
            f"\n[bold]Need to free up {space_to_free:.2f} GB to reach {target_free_gb} GB total free space[/bold]"
        )
        console.print("[bold]Scanning applications...[/bold]")

        # Get all applications
        apps = manager.get_applications()

        if not apps:
            console.print("[red]No applications found in /Applications[/red]")
            return

        # Display protected apps information
        manager.display_protected_apps_info()

        # Select apps to move
        selected_apps, space_to_free, current_free = (
            manager.select_apps_for_target_free_space(apps, target_free_gb)
        )

        if not selected_apps:
            console.print(
                "[red]No applications found that meet the size requirement[/red]"
            )
            return

        total_size = sum(app.size_gb for app in selected_apps)

        # Check for running applications
        apps_in_use = manager.check_apps_in_use(selected_apps)

        if apps_in_use:
            console.print(
                f"\n[yellow]⚠ Warning: {len(apps_in_use)} applications are currently running:[/yellow]"
            )
            for app in apps_in_use:
                console.print(f"  • {app.name}")
            console.print(
                "\n[dim]These applications may fail to move. Consider closing them first.[/dim]"
            )

            manager.show_close_apps_instructions(apps_in_use)

            if not Confirm.ask("Continue anyway?"):
                console.print("Operation cancelled.")
                return

        # Display selected apps
        console.print(
            f"\n[bold]Selected {len(selected_apps)} applications (Total: {total_size:.2f} GB)[/bold]"
        )
        console.print(
            f"[dim]This will free up {total_size:.2f} GB, giving you {current_free + total_size:.2f} GB total free space[/dim]"
        )
        manager.display_apps_table(selected_apps, "Applications to Move")

        # Time Machine workflow
        if use_time_machine:
            # Verify apps in Time Machine backup
            verified_apps = manager.tm_strategy.verify_apps_in_backup(selected_apps)

            if not verified_apps:
                console.print(
                    "\n[yellow]⚠ No apps were verified in Time Machine backup[/yellow]"
                )
                console.print("[dim]Falling back to external drive method...[/dim]\n")
                use_time_machine = False
            else:
                total_verified_size = sum(app.size_gb for app in verified_apps)

                # Show final confirmation
                console.print(
                    f"\n[bold yellow]⚠️  WARNING: This will DELETE the following apps:[/bold yellow]\n"
                )
                for app in verified_apps:
                    console.print(f"  • {app.name} ({app.size_gb:.2f} GB)")

                console.print(
                    f"\n[green]✓ These apps are backed up in Time Machine[/green]"
                )
                console.print(f"[green]✓ You can restore them anytime[/green]")
                console.print(
                    f"[green]✓ This will free up {total_verified_size:.2f} GB[/green]\n"
                )

                if Confirm.ask("Proceed with deletion?", default=False):
                    if manager.tm_strategy.delete_verified_apps(verified_apps):
                        new_free = manager.get_current_free_space()
                        console.print(
                            f"\n[bold green]✓ Success! Freed {total_verified_size:.2f} GB[/bold green]"
                        )
                        console.print(
                            f"[bold]New free space: {new_free:.2f} GB[/bold]\n"
                        )

                        # Show restoration guide
                        manager.tm_strategy.guide_restoration()
                    else:
                        console.print("\n[red]✗ Some apps could not be deleted[/red]")
                        console.print("[dim]You may need to delete them manually[/dim]")
                else:
                    console.print("\nOperation cancelled.")

                return

        # Select volume first (before asking about method)
        volume_selection = manager.select_volume()
        if not volume_selection:
            console.print("No volume selected. Operation cancelled.")
            return

        volume, existing_folder = volume_selection

        # Create backup folder
        backup_folder = manager.create_backup_folder(volume, existing_folder)
        if existing_folder:
            console.print(
                f"[green]Using existing backup folder: {backup_folder}[/green]"
            )
        else:
            console.print(f"[green]Created backup folder: {backup_folder}[/green]")

        # Ask user which approach they want
        console.print("\n[bold]Choose your approach:[/bold]")
        console.print("1. Generate manual commands (review before executing)")
        console.print("2. Proceed with automated script (default)")

        approach = Prompt.ask("Select option", choices=["1", "2"], default="2")

        if approach == "1":
            # Generate manual instructions
            console.print(
                "\n[bold cyan]═══════════════════════════════════════════════════════════[/bold cyan]"
            )
            console.print("[bold cyan]STEP 1: DRAG AND DROP APPS IN FINDER[/bold cyan]")
            console.print(
                "[bold cyan]═══════════════════════════════════════════════════════════[/bold cyan]"
            )
            console.print(
                "[yellow]Terminal commands don't work, but drag-and-drop does![/yellow]\n"
            )

            console.print("[bold]Instructions:[/bold]")
            console.print("1. Open Finder and navigate to: [cyan]/Applications[/cyan]")
            console.print(
                "2. Click on 'Size' column header to sort by size (largest first)"
            )
            console.print("3. Select the following applications:\n")

            for app in selected_apps:
                console.print(f"   [dim]• {app.name} ({app.size_gb:.2f} GB)[/dim]")

            console.print(f"\n4. Drag and drop them to: [cyan]{backup_folder}[/cyan]")
            console.print("5. Wait for the copy to complete")
            console.print(
                "6. Come back and run this script again with --fix-permissions"
            )

            console.print(
                "\n[bold cyan]═══════════════════════════════════════════════════════════[/bold cyan]"
            )
            console.print("[bold cyan]STEP 2: VERIFY THE MOVE[/bold cyan]")
            console.print(
                "[bold cyan]═══════════════════════════════════════════════════════════[/bold cyan]"
            )
            console.print(
                "[yellow]After drag-and-drop completes, verify that:[/yellow]"
            )
            console.print(f"[dim]1. Applications are in {backup_folder}[/dim]")
            console.print("[dim]2. Applications were removed from /Applications[/dim]")
            console.print(
                "[dim]3. Applications work when opened from the backup folder[/dim]"
            )

            console.print(
                "\n[bold cyan]═══════════════════════════════════════════════════════════[/bold cyan]"
            )
            console.print(
                "[bold cyan]STEP 3: DELETE COMMANDS (run from terminal)[/bold cyan]"
            )
            console.print(
                "[bold cyan]═══════════════════════════════════════════════════════════[/bold cyan]"
            )
            console.print(
                "[yellow]After verifying the apps work, delete them from the external drive:[/yellow]\n"
            )

            delete_commands = []
            for app in selected_apps:
                destination = backup_folder / app.path.name
                delete_commands.append(f"sudo rm -rf '{destination}'")

            for cmd in delete_commands:
                console.print(f"[dim]{cmd}[/dim]")

            console.print(
                "\n[bold green]Manual process instructions generated![/bold green]"
            )
            console.print(f"[bold]Backup location: {backup_folder}[/bold]")
            console.print(
                f"\n[bold yellow]📋 RESTORE COMMAND (save this for later):[/bold yellow]"
            )
            console.print(
                f"[bold cyan]sudo python {sys.argv[0]} --restore {backup_folder}[/bold cyan]"
            )
            return

        # Proceed with automated script (option 2)
        # Move applications
        success, failed_apps = manager.move_apps_to_volume(selected_apps, backup_folder)

        if success:
            new_free_space = manager.get_current_free_space()
            console.print(
                f"\n[bold green]✓ Successfully moved {len(selected_apps)} applications![/bold green]"
            )
            console.print(
                f"[bold green]New free space: {new_free_space:.2f} GB[/bold green]"
            )
            console.print(f"[bold]Backup location: {backup_folder}[/bold]")
            console.print(
                f"\n[bold yellow]📋 RESTORE COMMAND (save this for later):[/bold yellow]"
            )
            console.print(
                f"[bold cyan]sudo python {sys.argv[0]} --restore {backup_folder}[/bold cyan]"
            )
            console.print(
                f"[dim]Copy and save this command to restore your applications later[/dim]"
            )
        else:
            # Check what's in the backup folder
            moved_apps = [
                f for f in backup_folder.iterdir() if f.is_dir() and f.suffix == ".app"
            ]

            if moved_apps:
                console.print(
                    f"\n[green]✓ Successfully moved {len(moved_apps)} applications:[/green]"
                )
                for app in moved_apps:
                    console.print(f"  • {app.stem}")
                console.print(f"[bold]Backup location: {backup_folder}[/bold]")

            if failed_apps:
                console.print(
                    f"\n[yellow]⚠ {len(failed_apps)} applications required manual moving:[/yellow]"
                )
                for app in failed_apps:
                    console.print(f"  • {app.name}")
                console.print(f"[dim]These were moved manually as instructed.[/dim]")

            console.print(
                f"\n[bold yellow]📋 RESTORE COMMAND (save this for later):[/bold yellow]"
            )
            console.print(
                f"[bold cyan]sudo python {sys.argv[0]} --restore {backup_folder}[/bold cyan]"
            )
            console.print(
                f"[dim]Copy and save this command to restore your applications later[/dim]"
            )

    except KeyboardInterrupt:
        console.print("\n[yellow]Operation cancelled by user.[/yellow]")
    except Exception as e:
        console.print(f"\n[red]Unexpected error: {e}[/red]")
        sys.exit(1)


if __name__ == "__main__":
    main()
