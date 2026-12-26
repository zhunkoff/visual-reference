"""Exercise deployment and interrupted recovery in a disposable SFTP tree."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import deploy_site as deploy
from scripts import production_integrity as integrity


class LocalSFTPFile:
    def __init__(self, path, mode):
        self.handle = Path(path).open(mode)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.handle.close()

    def read(self):
        return self.handle.read()

    def write(self, data):
        return self.handle.write(data)

    def chmod(self, mode):
        os.fchmod(self.handle.fileno(), mode)


class LocalSFTP:
    def __init__(self, home):
        self.home = home
        self.fail_at = None
        self.rename_supported = True

    def normalize(self, path):
        return str((self.home / path).resolve())

    def lstat(self, path):
        return Path(path).lstat()

    def mkdir(self, path, mode):
        Path(path).mkdir(mode=mode)

    def open(self, path, mode):
        return LocalSFTPFile(path, mode)

    def posix_rename(self, source, target):
        if not self.rename_supported or target == self.fail_at:
            raise OSError("simulated SFTP rename failure")
        Path(source).replace(target)

    def rename(self, source, target):
        if Path(target).exists():
            raise FileExistsError(target)
        Path(source).rename(target)

    def remove(self, path):
        Path(path).unlink()

    def rmdir(self, path):
        Path(path).rmdir()

    def listdir(self, path):
        return [entry.name for entry in Path(path).iterdir()]


class DeploymentTests(unittest.TestCase):
    first_commit = "1" * 40
    second_commit = "2" * 40
    obsolete = "en/old-guide/old-guide.en.pdf"
    new_file = "ru/new-guide/new-guide.ru.pdf"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()
        self.home = self.directory / "home"
        self.root = self.home / deploy.DOCUMENT_ROOT
        self.root.mkdir(parents=True)
        self.other_site = self.home / "domains/other.example/public_html"
        self.other_site.mkdir(parents=True)
        (self.other_site / "index.html").write_bytes(b"other site")
        self.placeholder = b'<meta name="robots" content="noindex">'
        (self.root / "index.html").write_bytes(self.placeholder)
        (self.root / ".htaccess").write_bytes(b"host config")
        (self.root / "index.php").write_bytes(b"host default")
        self.sftp = LocalSFTP(self.home)
        self.remote = deploy.RemoteSite(self.sftp)
        self.first = self.create_site("first", self.obsolete)
        self.second = self.create_site("second", self.new_file)
        self.backup1 = self.directory / "backup1"
        self.backup2 = self.directory / "backup2"
        self.digest1 = deploy.digest(deploy.release(deploy.file_map(self.first), self.first_commit))
        self.digest2 = deploy.digest(deploy.release(deploy.file_map(self.second), self.second_commit))

    def create_site(self, name, extra):
        site = self.directory / name
        for path in deploy.FIXED_FILES | {extra}:
            target = site / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f"{name}: {path}".encode())
        return site

    def prepare_first(self):
        deploy.prepare(self.remote, self.first, self.backup1, self.first_commit, self.digest1, "101", "1")

    def prepare_second(self):
        deploy.prepare(self.remote, self.second, self.backup2, self.second_commit, self.digest2, "102", "1")

    def publish_second(self):
        deploy.publish(self.remote, self.second, self.backup2, self.second_commit, self.digest2)

    def assert_host_preserved(self):
        self.assertEqual((self.root / ".htaccess").read_bytes(), b"host config")
        self.assertEqual((self.root / "index.php").read_bytes(), b"host default")
        self.assertEqual((self.other_site / "index.html").read_bytes(), b"other site")
        self.assertEqual(list(self.root.glob(".world-illustrated-stage-*")), [])

    def assert_release(self, site, commit):
        files = deploy.file_map(site)
        for path, data in files.items():
            self.assertEqual((self.root / path).read_bytes(), data)
        self.assertEqual((self.root / deploy.MANIFEST).read_bytes(), deploy.release(files, commit))
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assert_host_preserved()

    def publish_first(self):
        self.prepare_first()
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        self.assertTrue((self.root / deploy.PENDING).is_file())
        deploy.finish(self.remote, self.backup1, "after")
        self.assert_release(self.first, self.first_commit)

    def test_publish_update_and_rollback(self):
        self.publish_first()
        self.assertEqual(integrity.target_release(self.backup1, "before")[1:], (None, None))
        self.assertEqual(integrity.target_release(self.backup1, "after")[1:],
                         (self.first_commit, self.digest1))
        (self.root / "en/old-guide/host.txt").write_bytes(b"keep")
        self.prepare_second()
        self.assertEqual(integrity.target_release(self.backup2, "before")[1:],
                         (self.first_commit, self.digest1))
        self.assertEqual(integrity.target_release(self.backup2, "after")[1:],
                         (self.second_commit, self.digest2))
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        self.assert_release(self.second, self.second_commit)
        self.assertFalse((self.root / self.obsolete).exists())
        self.assertEqual((self.root / "en/old-guide/host.txt").read_bytes(), b"keep")
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)
        self.assertFalse((self.root / self.new_file).exists())
        deploy.restore(self.remote, self.backup1)
        deploy.finish(self.remote, self.backup1, "before")
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        self.assertFalse((self.root / deploy.MANIFEST).exists())
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assertFalse((self.root / "en/index.html").exists())
        directories = {path.relative_to(self.root).as_posix() for path in self.root.rglob("*") if path.is_dir()}
        self.assertEqual(directories, {"en", "en/old-guide"})
        self.assertEqual((self.root / "en/old-guide/host.txt").read_bytes(), b"keep")
        self.assert_host_preserved()

    def test_locked_restore_cannot_be_superseded_by_another_manual_recovery(self):
        self.publish_first()
        self.prepare_second()
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        third = self.directory / "backup3"
        commit = "3" * 40
        checksum = deploy.digest(deploy.release(deploy.file_map(self.second), commit))
        deploy.prepare(self.remote, self.second, third, commit, checksum, "103", "1")
        github = Mock(spec=integrity.GitHub)
        records = []
        github.latest_deployment.side_effect = lambda environment: ({"id": 12} if environment == "production"
                                                                    else records[-1] if records else None)
        github.latest_status.return_value = None

        def api(path, body):
            owner = self.remote.read(deploy.OPERATION_LOCK)
            self.assertIsNotNone(owner)
            if path == "deployments":
                record = {"id": 45, "task": body["task"], "sha": body["ref"],
                          "environment": body["environment"], "payload": body["payload"]}
                records.append(record)
                # Another recovery pauses here in the original regression.
                # It must now stop before creating a record or changing files.
                with self.assertRaises(FileExistsError):
                    integrity.restore_release(github, deploy.RemoteSite(self.sftp), third)
                self.assertEqual(self.remote.read(deploy.OPERATION_LOCK), owner)
                self.assertEqual(len(records), 1)
                return record
            self.assertEqual(path, "deployments/45/statuses")
            self.assertEqual(body["state"], "success")
            self.assertIsNone(self.remote.read(deploy.PENDING))
            self.assertEqual(deploy.digest(self.remote.read(deploy.MANIFEST)), self.digest1)
            return {"id": 46, "state": "success", "environment": body["environment"]}

        github.api.side_effect = api
        with patch.object(deploy, "smoke") as smoke:
            smoke.side_effect = lambda *args, **kwargs: self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            integrity.restore_release(github, self.remote, self.backup2)
            smoke.assert_called_once()
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
        self.assert_release(self.first, self.first_commit)
        self.assertEqual(github.api.call_count, 2)

    def test_locked_publish_and_failed_record_completion_can_be_resumed(self):
        self.publish_first()
        self.prepare_second()
        github = Mock(spec=integrity.GitHub)
        production = {"id": 12}
        records = []
        github.latest_deployment.side_effect = lambda environment: (production if environment == "production"
                                                                    else records[-1] if records else None)
        github.previous_production_attempts.side_effect = lambda anchor, latest: [latest]
        github.latest_status.side_effect = lambda identifier: {"id": 13, "state": "failure"} if identifier == 13 else None
        fail_status = True

        def api(path, body):
            self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            if path == "deployments":
                record = {"id": 45, "task": body["task"], "sha": body["ref"],
                          "environment": body["environment"], "payload": body["payload"]}
                records.append(record)
                return record
            self.assertEqual(path, "deployments/45/statuses")
            self.assertIsNone(self.remote.read(deploy.PENDING))
            if fail_status:
                raise OSError("simulated GitHub status write failure")
            self.assertEqual(body["state"], "success")
            return {"id": 46, "state": "success", "environment": body["environment"]}

        github.api.side_effect = api
        with patch.object(deploy, "smoke") as smoke:
            smoke.side_effect = lambda *args, **kwargs: self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            with self.assertRaisesRegex(OSError, "status write failure"):
                integrity.publish_release(github, self.remote, self.second, self.backup2, self.second_commit, self.digest2)
        self.assert_release(self.second, self.second_commit)
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
        production["id"] = 13
        fail_status = False
        checked = []

        def fetch(path, **kwargs):
            self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            checked.append(path)
            relative = f"{path}index.html" if not path or path.endswith("/") else path
            data = self.remote.read(relative)
            return (integrity.Response(404) if data is None else
                    integrity.Response(200, deploy.digest(data), len(data), data if kwargs.get("include_body") else None))

        verify = integrity.verify_target_public
        with patch.object(integrity, "verify_target_public", side_effect=lambda backup, state: verify(backup, state, fetch)):
            changed = self.root / "robots.txt"
            original = changed.read_bytes()
            changed.write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "robots.txt"):
                integrity.resume_release(github, self.remote, self.backup2, "after", 45)
            self.assertEqual(github.api.call_count, 2)
            self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
            changed.write_bytes(original)
            integrity.resume_release(github, self.remote, self.backup2, "after", 45)
        self.assertEqual(github.api.call_count, 3)
        self.assertEqual(records[0]["payload"]["production_deployment_id"], 12)
        self.assertTrue({"", "en/", "ru/"} <= set(checked))
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))

    def test_uncertain_lock_acquisition_never_removes_owner(self):
        original = self.remote.stage_file

        def lost_ack(path, data):
            original(path, data)
            if path.name == deploy.OPERATION_LOCK:
                raise OSError("lost lock acknowledgement")

        with patch.object(self.remote, "stage_file", side_effect=lost_ack):
            with self.assertRaisesRegex(OSError, "lost lock acknowledgement"):
                with self.remote.operation_lock():
                    self.fail("uncertain lock ownership allowed an operation")
        owner = self.remote.read(deploy.OPERATION_LOCK)
        self.assertIsNotNone(owner)
        with self.assertRaises(FileExistsError):
            with self.remote.operation_lock():
                self.fail("stale lock was overwritten")
        self.assertEqual(self.remote.read(deploy.OPERATION_LOCK), owner)

    def test_failed_staging_preserves_previous_verified_record(self):
        self.publish_first()
        self.prepare_second()
        github = Mock(spec=integrity.GitHub)
        original = self.remote.stage_file

        def fail_staging(path, data):
            if path.name == "pending":
                raise OSError("staging failure before any live changes")
            original(path, data)

        with patch.object(self.remote, "stage_file", side_effect=fail_staging):
            with self.assertRaisesRegex(OSError, "staging failure"):
                integrity.publish_release(github, self.remote, self.second, self.backup2,
                                          self.second_commit, self.digest2)
        github.api.assert_not_called()
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
        self.assert_release(self.first, self.first_commit)

    def test_unacknowledged_release_identity_cannot_change_live_files(self):
        self.publish_first()
        self.prepare_second()
        github = Mock(spec=integrity.GitHub)
        github.latest_deployment.return_value = {"id": 12}
        github.api.return_value = {"id": 45, "task": integrity.RECORD_TASK,
                                   "environment": integrity.RECORD_ENVIRONMENT, "sha": self.first_commit}
        with self.assertRaisesRegex(ValueError, "unexpected identity"):
            integrity.publish_release(github, self.remote, self.second, self.backup2,
                                      self.second_commit, self.digest2)
        self.assertEqual(github.api.call_count, 1)
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
        self.assert_release(self.first, self.first_commit)

    def test_cli_mutating_commands_enter_managed_release_lifecycle(self):
        github = Mock(spec=integrity.GitHub)
        repo = "zhunkoff/world-illustrated"
        cases = (
            ("publish", ["--site", str(self.first), "--commit", self.first_commit,
                         "--artifact-digest", self.digest1], "publish_release",
             (github, self.remote, self.first, self.backup1, self.first_commit, self.digest1)),
            ("restore", [], "restore_release", (github, self.remote, self.backup1)),
            ("finish", ["--state", "before", "--record-id", "45"], "resume_release",
             (github, self.remote, self.backup1, "before", 45)),
        )
        for command, extra, method, expected in cases:
            argv = ["deploy_site.py", command, "--repo", repo, "--backup", str(self.backup1), *extra]
            with (self.subTest(command=command), patch("sys.argv", argv),
                  patch.object(deploy, "connect", return_value=contextlib.nullcontext(self.remote)),
                  patch.object(integrity, "GitHub", return_value=github),
                  patch.object(integrity, method) as operation):
                deploy.main()
                operation.assert_called_once_with(*expected)

    def test_conflict_after_staging_stops_before_publication_or_marker(self):
        self.publish_first()
        self.prepare_second()
        original_stage = self.remote.stage_file
        changed_path = "ru/index.html"
        changed = self.root / changed_path
        edit = b"host-side edit during staging"

        def stage_and_change(path, data):
            original_stage(path, data)
            if path.name == "pending":
                changed.write_bytes(edit)

        with patch.object(self.remote, "stage_file", side_effect=stage_and_change):
            with self.assertRaisesRegex(ValueError, "Remote file changed during staging"):
                self.publish_second()
        for path, data in deploy.file_map(self.first).items():
            self.assertEqual((self.root / path).read_bytes(), edit if path == changed_path else data)
        self.assertFalse((self.root / self.new_file).exists())
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assertEqual((self.root / deploy.MANIFEST).read_bytes(),
                         deploy.release(deploy.file_map(self.first), self.first_commit))
        self.assert_host_preserved()

    def test_conflict_after_staging_stops_before_restoration_or_marker(self):
        self.publish_first()
        self.prepare_second()
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        original_stage = self.remote.stage_file
        changed_path = "ru/index.html"
        edit = b"host-side edit during restoration staging"

        def stage_and_change(path, data):
            original_stage(path, data)
            if path.name == "pending":
                (self.root / changed_path).write_bytes(edit)

        with patch.object(self.remote, "stage_file", side_effect=stage_and_change):
            with self.assertRaisesRegex(ValueError, "Remote file changed during staging"):
                deploy.restore(self.remote, self.backup2)
        for path, data in deploy.file_map(self.second).items():
            self.assertEqual((self.root / path).read_bytes(), edit if path == changed_path else data)
        self.assertFalse((self.root / self.obsolete).exists())
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assertEqual((self.root / deploy.MANIFEST).read_bytes(),
                         deploy.release(deploy.file_map(self.second), self.second_commit))
        self.assert_host_preserved()

    def test_directory_conflict_after_staging_stops_before_publication(self):
        self.prepare_first()
        original_stage = self.remote.stage_file

        def stage_and_create(path, data):
            original_stage(path, data)
            if path.name == "pending":
                directory = self.root / "ru"
                directory.mkdir()
                (directory / "host.txt").write_bytes(b"new host file")

        with patch.object(self.remote, "stage_file", side_effect=stage_and_create):
            with self.assertRaisesRegex(ValueError, "Remote directory differs"):
                deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        self.assertFalse((self.root / "assets").exists())
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assertEqual((self.root / "ru/host.txt").read_bytes(), b"new host file")
        self.assert_host_preserved()

    def test_rollback_removes_only_new_empty_directories(self):
        # A previously existing empty directory is host-managed, as is an
        # unrelated file placed in a new directory between production runs.
        original = self.root / "en/old-guide"
        original.mkdir(parents=True)
        self.publish_first()
        (self.root / "ru/host.txt").write_bytes(b"host file")
        deploy.restore(self.remote, self.backup1)
        deploy.finish(self.remote, self.backup1, "before")
        self.assertTrue(original.is_dir())
        self.assertEqual(list(original.iterdir()), [])
        self.assertFalse((self.root / "assets").exists())
        self.assertEqual(list((self.root / "ru").iterdir()), [self.root / "ru/host.txt"])
        self.assertEqual((self.root / "ru/host.txt").read_bytes(), b"host file")
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assert_host_preserved()

    def test_interrupted_directory_cleanup_is_retryable(self):
        self.publish_first()
        original_rmdir = self.sftp.rmdir

        def lose_ack(path):
            original_rmdir(path)
            if path == str(self.root / "en/old-guide"):
                raise OSError("lost directory deletion acknowledgement")

        with patch.object(self.sftp, "rmdir", side_effect=lose_ack):
            with self.assertRaisesRegex(OSError, "lost directory deletion acknowledgement"):
                deploy.restore(self.remote, self.backup1)
        self.assertTrue((self.root / deploy.PENDING).is_file())
        self.assertFalse((self.root / "en/old-guide").exists())
        with self.assertRaisesRegex(ValueError, "Empty directory remains"):
            deploy.finish(self.remote, self.backup1, "before")
        deploy.restore(self.remote, self.backup1)
        deploy.finish(self.remote, self.backup1, "before")
        self.assertEqual({entry.name for entry in self.root.iterdir()}, {"index.html", "index.php", ".htaccess"})
        self.assert_host_preserved()

    def test_recovery_plan_validates_directory_inventory(self):
        (self.root / "en/old-guide").mkdir(parents=True)
        self.prepare_first()
        plan_path = self.backup1 / "plan.json"
        original = json.loads(plan_path.read_bytes())
        for path, value in (("en", False), ("ru", 1), ("../other.example", False)):
            with self.subTest(path=path, value=value):
                plan = json.loads(deploy.json_bytes(original))
                plan["directories"][path] = value
                plan_path.write_bytes(deploy.json_bytes(plan))
                with self.assertRaisesRegex(ValueError, "Recovery plan"):
                    deploy.load_backup(self.backup1)
        plan = json.loads(deploy.json_bytes(original))
        del plan["directories"]["assets"]
        plan_path.write_bytes(deploy.json_bytes(plan))
        with self.assertRaisesRegex(ValueError, "directory inventory"):
            deploy.load_backup(self.backup1)
        plan_path.write_bytes(deploy.json_bytes(original))
        deploy.verify_backup_source(self.backup1, self.first_commit, "101", "1")

    def test_lost_staging_mkdir_acknowledgement_has_logged_path(self):
        self.prepare_first()
        mkdir = self.sftp.mkdir

        def lose_ack(path, mode):
            mkdir(path, mode)
            if ".world-illustrated-stage-" in path:
                raise OSError("lost mkdir acknowledgement")

        output = io.StringIO()
        with patch.object(self.sftp, "mkdir", side_effect=lose_ack), contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(OSError, "lost mkdir acknowledgement"):
                deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        stage, = self.root.glob(".world-illustrated-stage-*")
        self.assertIn(stage.name, output.getvalue())
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        stage.rmdir()
        self.assert_host_preserved()

    def test_partial_publish_can_be_restored_and_retried(self):
        self.publish_first()
        self.prepare_second()
        self.sftp.fail_at = str(self.root / "en/index.html")
        with self.assertRaisesRegex(OSError, "simulated"):
            self.publish_second()
        self.assertNotEqual((self.root / "assets/site.css").read_bytes(),
                            (self.first / "assets/site.css").read_bytes())
        self.assertTrue((self.root / deploy.PENDING).is_file())
        self.sftp.fail_at = None
        deploy.restore(self.remote, self.backup2)
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        self.assert_release(self.second, self.second_commit)

    def test_unsupported_atomic_overwrite_leaves_live_site_unchanged(self):
        self.prepare_first()
        self.sftp.rename_supported = False
        with self.assertRaisesRegex(OSError, "simulated"):
            deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        self.assertFalse((self.root / "en").exists())
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assert_host_preserved()

    def test_unmanaged_and_symlink_paths_are_rejected(self):
        (self.root / "en").mkdir()
        target = self.root / "en/index.html"
        target.write_bytes(b"host file")
        with self.assertRaisesRegex(ValueError, "Unmanaged file"):
            self.prepare_first()
        target.unlink()
        (self.root / "en").rmdir()
        (self.root / "en").symlink_to(self.other_site, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real SFTP directory"):
            self.prepare_first()
        self.assert_host_preserved()

    def swap_root_parent(self):
        original = self.root.parent.with_name("original-world-illustrated")
        self.root.parent.rename(original)
        self.root.parent.symlink_to(self.other_site.parent, target_is_directory=True)
        return original / "public_html"

    def test_substituted_root_parent_rejected_even_after_publish_preflight(self):
        self.prepare_first()
        original_apply = self.remote.apply
        original_root = None

        def substitute_parent(*args):
            nonlocal original_root
            original_root = self.swap_root_parent()
            return original_apply(*args)

        with patch.object(self.remote, "apply", side_effect=substitute_parent):
            with self.assertRaisesRegex(ValueError, "real SFTP directory"):
                deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        self.assertEqual(list(self.other_site.iterdir()), [self.other_site / "index.html"])
        self.assertEqual((self.other_site / "index.html").read_bytes(), b"other site")
        self.assertEqual((original_root / "index.html").read_bytes(), self.placeholder)

    def test_substituted_stage_parent_is_not_used_for_cleanup_or_upload(self):
        self.prepare_first()
        original_stage_file = self.remote.stage_file
        original_root = None

        def substitute_parent(path, data):
            nonlocal original_root
            if original_root is None:
                original_root = self.swap_root_parent()
                # Identically named files in the other site must survive cleanup.
                wrong_stage = self.other_site / path.parent.name
                wrong_stage.mkdir()
                (wrong_stage / path.name).write_bytes(b"other site file")
            return original_stage_file(path, data)

        with patch.object(self.remote, "stage_file", side_effect=substitute_parent):
            with self.assertRaisesRegex(ValueError, "real SFTP directory"):
                deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        wrong_stage, = self.other_site.glob(".world-illustrated-stage-*")
        self.assertEqual((wrong_stage / "0").read_bytes(), b"other site file")
        self.assertEqual((original_root / "index.html").read_bytes(), self.placeholder)

    def test_pending_marker_blocks_different_release_and_backup(self):
        self.publish_first()
        addition = self.directory / "addition"
        shutil.copytree(self.first, addition)
        orphan = "en/aaa/aaa.en.pdf"
        failing = "en/aaa/aaa.en.png"
        for path in (orphan, failing):
            target = addition / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.encode())
        checksum = deploy.digest(deploy.release(deploy.file_map(addition), self.second_commit))
        deploy.prepare(self.remote, addition, self.backup2, self.second_commit, checksum, "102", "1")
        self.sftp.fail_at = str(self.root / failing)
        with self.assertRaisesRegex(OSError, "simulated"):
            deploy.publish(self.remote, addition, self.backup2, self.second_commit, checksum)
        self.assertTrue((self.root / orphan).is_file())
        self.assertEqual(json.loads((self.root / deploy.MANIFEST).read_bytes())["commit"], self.first_commit)
        third_commit = "3" * 40
        third_digest = deploy.digest(deploy.release(deploy.file_map(self.first), third_commit))
        with self.assertRaisesRegex(ValueError, "run 102 attempt 1"):
            deploy.prepare(self.remote, self.first, self.directory / "backup3", third_commit,
                           third_digest, "103", "1")
        with self.assertRaisesRegex(ValueError, "run 102 attempt 1"):
            deploy.restore(self.remote, self.backup1)
        self.sftp.fail_at = None
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assertFalse((self.root / orphan).exists())
        self.assert_release(self.first, self.first_commit)
        deploy.prepare(self.remote, self.first, self.directory / "backup3", third_commit,
                       third_digest, "103", "1")

    def test_marker_persists_until_verified_finalization_and_recovery(self):
        self.publish_first()
        self.prepare_second()
        self.publish_second()
        with self.assertRaisesRegex(ValueError, "run 102 attempt 1"):
            deploy.prepare(self.remote, self.first, self.directory / "backup3", self.first_commit,
                           self.digest1, "103", "1")
        (self.root / "assets/site.css").write_bytes(b"unexpected")
        with self.assertRaisesRegex(ValueError, "verification failed"):
            deploy.finish(self.remote, self.backup2, "after")
        self.assertTrue((self.root / deploy.PENDING).is_file())
        (self.root / "assets/site.css").write_bytes((self.second / "assets/site.css").read_bytes())
        deploy.restore(self.remote, self.backup2)
        self.assertTrue((self.root / deploy.PENDING).is_file())
        deploy.finish(self.remote, self.backup2, "before")
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)

    def test_lost_acknowledgement_when_creating_marker_blocks_new_deployment(self):
        self.prepare_first()
        original_rename = self.sftp.rename

        def lose_ack(source, target):
            original_rename(source, target)
            if target == str(self.root / deploy.PENDING):
                raise OSError("lost transaction acknowledgement")

        with patch.object(self.sftp, "rename", side_effect=lose_ack):
            with self.assertRaisesRegex(OSError, "lost transaction acknowledgement"):
                deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        self.assertTrue((self.root / deploy.PENDING).is_file())
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        with self.assertRaisesRegex(ValueError, "run 101 attempt 1"):
            self.prepare_second()
        deploy.restore(self.remote, self.backup1)
        deploy.finish(self.remote, self.backup1, "before")
        self.assertFalse((self.root / deploy.PENDING).exists())
        self.assert_host_preserved()

    def test_lost_acknowledgement_after_deleting_obsolete_file_is_recoverable(self):
        self.publish_first()
        self.prepare_second()
        original_remove = self.sftp.remove

        def lose_ack(path):
            original_remove(path)
            if path == str(self.root / self.obsolete):
                raise OSError("lost deletion acknowledgement")

        with patch.object(self.sftp, "remove", side_effect=lose_ack):
            with self.assertRaisesRegex(OSError, "lost deletion acknowledgement"):
                self.publish_second()
        self.assertFalse((self.root / self.obsolete).exists())
        self.assertTrue((self.root / deploy.PENDING).is_file())
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)

    def test_recovery_backup_must_match_source_run_attempt_and_commit(self):
        self.prepare_first()
        deploy.verify_backup_source(self.backup1, self.first_commit, "101", "1")
        for commit, run_id, attempt in ((self.second_commit, "101", "1"),
                                        (self.first_commit, "102", "1"),
                                        (self.first_commit, "101", "2")):
            with self.subTest(commit=commit, run_id=run_id, attempt=attempt):
                with self.assertRaisesRegex(ValueError, "requested deployment run"):
                    deploy.verify_backup_source(self.backup1, commit, run_id, attempt)

    def test_interrupted_restore_is_retryable(self):
        self.publish_first()
        self.prepare_second()
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        self.sftp.fail_at = str(self.root / "en/index.html")
        with self.assertRaisesRegex(OSError, "simulated"):
            deploy.restore(self.remote, self.backup2)
        self.assertTrue((self.root / deploy.PENDING).is_file())
        self.sftp.fail_at = None
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)

    def test_recovery_refuses_unrelated_changes_and_tampered_backup(self):
        self.publish_first()
        target = self.root / "index.html"
        target.write_bytes(b"unrelated manual edit")
        with self.assertRaisesRegex(ValueError, "differs from both"):
            deploy.restore(self.remote, self.backup1)
        self.assertEqual(target.read_bytes(), b"unrelated manual edit")
        plan = self.backup1 / "plan.json"
        data = json.loads(plan.read_bytes())
        data["before"]["../other.example/index.html"] = None
        data["after"]["../other.example/index.html"] = None
        plan.write_bytes(deploy.json_bytes(data))
        with self.assertRaisesRegex(ValueError, "Unexpected site path"):
            deploy.restore(self.remote, self.backup1)
        self.assert_host_preserved()

    def test_incomplete_recovery_plan_rejected_even_when_saved_file_removed(self):
        self.publish_first()
        self.prepare_second()
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        plan_path = self.backup2 / "plan.json"
        original = json.loads(plan_path.read_bytes())
        for omitted in ("assets/site.css", self.new_file):
            with self.subTest(omitted=omitted):
                plan = json.loads(deploy.json_bytes(original))
                del plan["before"][omitted]
                del plan["after"][omitted]
                plan_path.write_bytes(deploy.json_bytes(plan))
                saved = self.backup2 / "files" / omitted
                if saved.exists():
                    # Even a plan and matching truncated inventory cannot hide
                    # a missing file from the saved prior release manifest.
                    saved.unlink()
                with self.assertRaisesRegex(ValueError, "Recovery plan differs from"):
                    deploy.restore(self.remote, self.backup2)
                if omitted == "assets/site.css":
                    saved.write_bytes((self.first / omitted).read_bytes())
                self.assert_release(self.second, self.second_commit)
        plan_path.write_bytes(deploy.json_bytes(original))
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)

    def test_publish_requires_exact_validated_artifact(self):
        before = self.first / "en/index.html"
        original = before.read_bytes()
        before.write_bytes(b"changed artifact")
        with self.assertRaisesRegex(ValueError, "differs from the validated build digest"):
            self.prepare_first()
        self.assertFalse(self.backup1.exists())
        before.write_bytes(original)
        missing = self.first / self.obsolete
        original_guide = missing.read_bytes()
        missing.unlink()
        with self.assertRaisesRegex(ValueError, "differs from the validated build digest"):
            self.prepare_first()
        missing.write_bytes(original_guide)
        self.prepare_first()
        before.write_bytes(b"changed again")
        with self.assertRaisesRegex(ValueError, "differs from the validated build digest"):
            deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        self.assert_host_preserved()
        before.write_bytes(original)
        deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        deploy.finish(self.remote, self.backup1, "after")
        self.assert_release(self.first, self.first_commit)


class HttpSmokeTests(unittest.TestCase):
    def test_exact_status_and_body_are_required(self):
        url = "https://world-illustrated.com/en/"
        expected = b"expected page"

        def response(status, content):
            def run(args, **kwargs):
                Path(args[args.index("--output") + 1]).write_bytes(content)
                return subprocess.CompletedProcess(args, 0, stdout=status)
            return run

        for status in ("302", "204", "304"):
            with self.subTest(status=status), patch.object(deploy.subprocess, "run", side_effect=response(status, expected)):
                with self.assertRaisesRegex(ValueError, "Expected HTTP 200"):
                    deploy.verify_http_page(url, expected)
        with patch.object(deploy.subprocess, "run", side_effect=response("200", b"wrong page")):
            with self.assertRaisesRegex(ValueError, "differs from"):
                deploy.verify_http_page(url, expected)
        with patch.object(deploy.subprocess, "run", side_effect=response("200", expected)):
            deploy.verify_http_page(url, expected)

    def test_smoke_checks_root_and_both_catalogs(self):
        with tempfile.TemporaryDirectory() as directory:
            site = Path(directory)
            for route in ("", "en", "ru"):
                page = site / route / "index.html"
                page.parent.mkdir(exist_ok=True)
                page.write_bytes(route.encode())
            with patch.object(deploy, "verify_http_page") as verify:
                deploy.smoke(site, "1")
            self.assertEqual([call.args for call in verify.call_args_list], [
                ("https://world-illustrated.com/?revision=1", b""),
                ("https://world-illustrated.com/en/?revision=1", b"en"),
                ("https://world-illustrated.com/ru/?revision=1", b"ru"),
            ])
            (site / "en/index.html").unlink()
            (site / "ru/index.html").unlink()
            with patch.object(deploy, "verify_http_page") as verify:
                deploy.smoke(site, "2", allow_missing=True)
            verify.assert_called_once_with("https://world-illustrated.com/?revision=2", b"")


if __name__ == "__main__":
    unittest.main()
