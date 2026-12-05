"""Restore safety checks using temporary files and mocked macOS commands."""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "free-up-space-macos.py"
spec = importlib.util.spec_from_file_location("space_manager", SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.apps = self.root / "Applications"
        self.apps.mkdir()
        self.backup = self.root / "backup"
        self.source = self.backup / "Applications" / "Example.app"
        self.source.mkdir(parents=True)
        self.dest = self.apps / "Example.app"
        self.dest.mkdir()
        (self.dest / "original").write_text("keep me")
        self.strategy = module.TimeManagementStrategy(self.apps)
        self.log = self.enterContext(patch.object(module, "action_log"))
        self.enterContext(patch.object(module, "console"))
        self.confirm = self.enterContext(patch.object(module.Confirm, "ask", return_value=True))
        self.run = self.enterContext(patch("subprocess.run", side_effect=self.fake_command))

    def fake_command(self, args, **kwargs):
        if args == ["tmutil", "listbackups"]:
            return subprocess.CompletedProcess(args, 0, str(self.backup) + "\n", "")
        self.assertEqual(args[:2], ["tmutil", "restore"])
        restored = Path(args[3])
        self.assertTrue(restored.parent.is_relative_to(self.apps))
        self.assertNotEqual(restored, self.dest)
        restored.mkdir()
        (restored / "restored").write_text("fresh copy")
        return subprocess.CompletedProcess(args, 0, "", "")

    def assert_original_intact(self):
        self.assertEqual((self.dest / "original").read_text(), "keep me")
        self.assertEqual(list(self.apps.iterdir()), [self.dest])

    def test_invalid_names_never_run_commands(self):
        for name in ("", ".", "..", ".app", "../Example", "/tmp/Example.app", "a/b", "a\\b", "a\0b"):
            with self.subTest(name=name):
                self.assertFalse(self.strategy.restore_latest_app_from_tm(name, assume_yes=True))
        self.run.assert_not_called()
        self.assert_original_intact()

    def test_declined_replacement_leaves_original(self):
        self.confirm.return_value = False
        self.assertFalse(self.strategy.restore_latest_app_from_tm("Example"))
        self.assertEqual(self.run.call_count, 1)
        self.assert_original_intact()

    def test_success_replaces_only_after_restore_and_cleans_staging(self):
        def command(args, **kwargs):
            self.assertTrue((self.dest / "original").exists())
            return self.fake_command(args, **kwargs)
        self.run.side_effect = command
        self.assertTrue(self.strategy.restore_latest_app_from_tm("Example"))
        self.confirm.assert_called_once()
        self.assertEqual((self.dest / "restored").read_text(), "fresh copy")
        self.assertEqual(list(self.apps.iterdir()), [self.dest])

    def test_app_named_previous_does_not_collide_with_rollback_copy(self):
        self.source = self.source.rename(self.source.with_name("previous.app"))
        self.dest = self.dest.rename(self.dest.with_name("previous.app"))
        self.assertTrue(self.strategy.restore_latest_app_from_tm("previous"))
        self.assertTrue((self.dest / "restored").exists())
        self.assertEqual(list(self.apps.iterdir()), [self.dest])

    def test_assume_yes_skips_prompt(self):
        self.assertTrue(self.strategy.restore_latest_app_from_tm("Example.app", assume_yes=True))
        self.confirm.assert_not_called()

    def test_new_app_installed_without_prompt(self):
        (self.dest / "original").unlink()
        self.dest.rmdir()
        self.assertTrue(self.strategy.restore_latest_app_from_tm("Example"))
        self.confirm.assert_not_called()
        self.assertTrue((self.dest / "restored").exists())

    def test_restore_failure_or_exception_preserves_original(self):
        for failure in (1, OSError("restore failed"), KeyboardInterrupt()):
            with self.subTest(failure=failure):
                def command(args, **kwargs):
                    result = self.fake_command(args, **kwargs)
                    if args[1] == "restore":
                        if isinstance(failure, BaseException):
                            raise failure
                        result.returncode = failure
                        result.stderr = "restore failed"
                    return result
                self.run.side_effect = command
                if isinstance(failure, KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.strategy.restore_latest_app_from_tm("Example")
                else:
                    self.assertFalse(self.strategy.restore_latest_app_from_tm("Example"))
                self.assert_original_intact()

    def test_success_exit_without_app_is_failure(self):
        self.run.side_effect = [
            subprocess.CompletedProcess([], 0, str(self.backup), ""),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
        self.assertFalse(self.strategy.restore_latest_app_from_tm("Example"))
        self.assert_original_intact()

    def test_install_failure_rolls_back_original(self):
        real_rename = Path.rename
        def rename(path, target):
            if path.parent.name.startswith(".free-up-space-restore-"):
                raise OSError("install failed")
            return real_rename(path, target)
        with patch.object(Path, "rename", rename):
            self.assertFalse(self.strategy.restore_latest_app_from_tm("Example"))
        self.assert_original_intact()

    def test_interrupted_install_rolls_back_original(self):
        real_rename = Path.rename
        def rename(path, target):
            if path.parent.name.startswith(".free-up-space-restore-"):
                raise KeyboardInterrupt()
            return real_rename(path, target)
        with patch.object(Path, "rename", rename):
            with self.assertRaises(KeyboardInterrupt):
                self.strategy.restore_latest_app_from_tm("Example")
        self.assert_original_intact()

    def test_failed_rollback_keeps_original_for_recovery(self):
        real_rename = Path.rename
        def rename(path, target):
            if path.parent != self.apps:
                raise OSError("install and rollback failed")
            return real_rename(path, target)
        with patch.object(Path, "rename", rename):
            self.assertFalse(self.strategy.restore_latest_app_from_tm("Example"))
        originals = list(self.apps.glob(".free-up-space-restore-*/original/Example.app/original"))
        self.assertEqual(len(originals), 1)
        self.assertEqual(originals[0].read_text(), "keep me")
        self.assertTrue(any(
            call.kwargs.get("reason") == "original_preserved_for_recovery"
            for call in self.log.log.call_args_list
        ))

    def test_symlink_destination_rejected_including_dangling(self):
        (self.dest / "original").unlink()
        self.dest.rmdir()
        for target in (self.source, self.root / "missing"):
            with self.subTest(target=target):
                self.dest.symlink_to(target)
                self.run.reset_mock()
                self.assertFalse(self.strategy.restore_latest_app_from_tm("Example", assume_yes=True))
                self.assertEqual(self.run.call_count, 1)
                self.assertTrue(self.dest.is_symlink())
                self.dest.unlink()

    def test_destination_appearing_during_restore_is_untouched(self):
        (self.dest / "original").unlink()
        self.dest.rmdir()
        def command(args, **kwargs):
            result = self.fake_command(args, **kwargs)
            if args[1] == "restore":
                self.dest.mkdir()
                (self.dest / "original").write_text("keep me")
            return result
        self.run.side_effect = command
        self.assertFalse(self.strategy.restore_latest_app_from_tm("Example"))
        self.assert_original_intact()

    def test_newest_backup_containing_app_is_selected(self):
        newer = self.root / "newer"
        newest = self.root / "newest"
        (newer / "Applications" / "Example.app").mkdir(parents=True)
        newest.mkdir()
        def command(args, **kwargs):
            if args[1] == "listbackups":
                return subprocess.CompletedProcess(args, 0, f"{self.backup}\n{newer}\n{newest}\n", "")
            self.assertEqual(Path(args[2]), newer / "Applications" / "Example.app")
            return self.fake_command(args, **kwargs)
        self.run.side_effect = command
        self.assertTrue(self.strategy.restore_latest_app_from_tm("Example"))

    def test_unavailable_backups_and_missing_app_preserve_original(self):
        for result in (
            subprocess.CompletedProcess([], 1, "", "unavailable"),
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, str(self.root / "missing"), ""),
            OSError("tmutil unavailable"),
        ):
            with self.subTest(result=result):
                self.run.side_effect = [result]
                self.assertFalse(self.strategy.restore_latest_app_from_tm("Example"))
                self.assert_original_intact()

    def test_batch_skips_comments_and_reports_failures(self):
        with patch.object(self.strategy, "restore_latest_app_from_tm", side_effect=[True, False]) as restore:
            result = self.strategy.restore_apps_from_tm(["", " # note", " Example ", "Missing"], assume_yes=True)
        self.assertEqual(result, (1, ["Missing"]))
        self.assertEqual(restore.call_args_list[0].args, ("Example",))
        self.assertEqual(restore.call_count, 2)


class LoggerTests(unittest.TestCase):
    def test_unwritable_log_does_not_interrupt_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            logger = module.ActionLogger(Path(directory))
            logger.log("test", result="success", path=Path("Example.app"))


if __name__ == "__main__":
    unittest.main()
