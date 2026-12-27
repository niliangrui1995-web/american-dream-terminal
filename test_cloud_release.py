"""Offline tests for the one-shot Dot launcher. Never use a live repository or credentials."""
import io
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

import cloud_release as cr


OLD, NEW = "1" * 40, "2" * 40


def fixture(previous=OLD, advertised=NEW, fetched=NEW):
    source = object.__new__(cr.Source)

    def git(op, *args, **kwargs):
        if op == "for-each-ref":
            return previous.encode()
        if op == "ls-remote":
            return f"{advertised}\t{cr.MAIN}\n".encode()
        if op == "rev-parse":
            return fetched.encode()
        return b""

    source.git = Mock(side_effect=git)
    return source


class GitChecks(unittest.TestCase):
    def test_fast_forward_and_successful_rollover(self):
        source = fixture()
        self.assertEqual(source.selected(), (OLD, NEW))
        source.git.assert_any_call("fsck", "--strict", "--no-dangling", NEW)
        source.git.assert_any_call("merge-base", "--is-ancestor", OLD, NEW)
        source.accept(OLD, NEW)
        self.assertEqual(source.git.call_args_list[-2:], [
            call("update-ref", cr.PREVIOUS, OLD), call("update-ref", cr.ACTIVE, NEW, OLD)])

    def test_change_during_fetch_stops(self):
        source = fixture(fetched=OLD)
        with self.assertRaisesRegex(ValueError, "提交发生变化"):
            source.selected()

    def test_fails_closed_on_rewrite_or_corruption(self):
        for failed in ("merge-base", "fsck"):
            source = fixture()
            git = source.git.side_effect

            def reject(op, *args, **kwargs):
                if op == failed:
                    raise RuntimeError("verification")
                return git(op, *args, **kwargs)

            source.git.side_effect = reject
            with self.assertRaisesRegex(RuntimeError, "verification"):
                source.selected()

    def test_outage_needs_verified_commit_and_still_checks_it(self):
        source = fixture()
        source.git.side_effect = [OLD.encode(), cr.Offline("unreachable"), b""]
        with self.assertLogs(level="WARNING"):
            self.assertEqual(source.selected(), (OLD, OLD))
        source.git.assert_called_with("fsck", "--strict", "--no-dangling", OLD)
        source.git.side_effect = [b"", cr.Offline("unreachable")]
        with self.assertRaises(cr.Offline):
            source.selected()

    def test_git_never_receives_credentials_or_user_git_settings(self):
        with patch.dict(cr.os.environ, {"GITHUB_TOKEN": "example", "GIT_CONFIG_COUNT": "2",
                                        "PUBLISH_KEY": "example"}), patch.object(Path, "exists", return_value=True):
            source = cr.Source(Path.cwd())
        with patch.object(subprocess, "run") as command:
            command.return_value = subprocess.CompletedProcess([], 128, b"", b"Connection reset by peer")
            with self.assertRaises(cr.Offline):
                source.git("ls-remote", online=True)
            env = command.call_args.kwargs["env"]
            self.assertFalse(set(env) & {"GITHUB_TOKEN", "GIT_CONFIG_COUNT", "PUBLISH_KEY"})
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
            command.return_value.stderr = b"SSL certificate verification failed"
            with self.assertRaises(RuntimeError) as error:
                source.git("ls-remote", online=True)
            self.assertNotIsInstance(error.exception, cr.Offline)

    def test_rejects_untrusted_archive_before_writing(self):
        for name, sha in (("../secret", NEW), ("data/market", NEW),
                          ("publish.key", NEW), ("cloud_once.py", OLD)):
            buf = io.BytesIO()
            with ZipFile(buf, "w") as bundle:
                bundle.comment = sha.encode()
                bundle.writestr(name, b"test")
            source = fixture()
            source.git.side_effect = [b"1234567890", buf.getvalue()]
            with patch.object(Path, "open") as opened, self.assertRaises(ValueError):
                source.checkout(NEW, Path("staging"))
            opened.assert_not_called()


    def test_dependency_mismatch_stops(self):
        spec = Mock()
        spec.read_text.return_value = "# test\nexample==1.1\n"
        with patch.object(cr.metadata, "version", return_value="1.0"):
            with self.assertRaisesRegex(ValueError, "example==1.1"):
                cr.dependencies(spec)

class Deployment(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / "mock-dot"
        self.source = self.enterContext(patch.object(cr, "Source")).return_value
        self.source.selected.return_value = OLD, NEW
        folder = self.enterContext(patch.object(cr.tempfile, "TemporaryDirectory"))
        folder.return_value.__enter__.return_value = str(self.root / "candidate")
        self.enterContext(patch.object(cr, "dependencies"))
        self.enterContext(patch.object(Path, "is_file", return_value=True))
        self.link = self.enterContext(patch.object(Path, "symlink_to"))
        self.run = self.enterContext(patch.object(subprocess, "run"))

    def test_tests_before_publication_and_state_switch(self):
        self.assertEqual(cr.release(self.root, "https://example.org", True), NEW)
        commands = [item.args[0] for item in self.run.call_args_list]
        self.assertIn("unittest", commands[1])
        self.assertEqual(commands[2][-7:], ["cloud_once.py", "--url", "https://example.org", "--key",
                                            str(self.root / "publish.key"), "--deploy-site", "--offline"])
        self.assertTrue(self.run.call_args.kwargs["check"])
        self.assertEqual(self.run.call_args.kwargs["env"]["DREAM_SOURCE_SHA"], NEW)
        self.link.assert_any_call(self.root / "data", target_is_directory=True)
        self.link.assert_any_call(self.root / "company-names.local.json")
        self.source.accept.assert_called_once_with(OLD, NEW)

    def test_failed_test_never_mounts_data_or_switches_versions(self):
        self.run.side_effect = [None, subprocess.CalledProcessError(1, ["unittest"])]
        with self.assertRaises(subprocess.CalledProcessError):
            cr.release(self.root, "https://example.org")
        self.link.assert_not_called()
        self.source.accept.assert_not_called()

    def test_failed_publish_keeps_previous(self):
        self.run.side_effect = [None, None, subprocess.CalledProcessError(1, ["cloud_once.py"])]
        with self.assertRaises(subprocess.CalledProcessError):
            cr.release(self.root, "https://example.org")
        self.source.accept.assert_not_called()

    def test_unchanged_version_reuses_verified_code(self):
        self.source.selected.return_value = OLD, OLD
        self.assertEqual(cr.release(self.root, "https://example.org"), OLD)
        self.run.assert_called_once()
        self.assertNotIn("--offline", self.run.call_args.args[0])
        self.source.accept.assert_not_called()


if __name__ == "__main__":
    unittest.main()
