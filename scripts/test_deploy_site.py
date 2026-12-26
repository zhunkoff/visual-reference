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

    def verified_github(self):
        github = Mock(spec=integrity.GitHub)
        record = {"id": 44, "task": integrity.RECORD_TASK, "sha": self.first_commit,
                  "payload": {"schema": 1, "commit": self.first_commit,
                              "manifest_sha256": self.digest1, "production_deployment_id": 12}}
        github.latest_deployment.side_effect = lambda environment: {"id": 12} if environment == "production" else record
        github.latest_status.return_value = {"state": "success"}
        return github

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

    def prepare_mixed_delta(self):
        # Only the CSS, one removed guide file and one added guide file differ.
        unchanged = deploy.FIXED_FILES - {"assets/site.css"}
        for path in unchanged:
            (self.second / path).write_bytes((self.first / path).read_bytes())
        self.digest2 = deploy.digest(deploy.release(deploy.file_map(self.second), self.second_commit))
        self.publish_first()
        return unchanged

    def test_delta_never_transfers_unchanged_files_and_retains_full_manifests(self):
        unchanged = self.prepare_mixed_delta()
        self.remote.metrics = deploy.DeploymentMetrics()
        with patch.object(self.sftp, "open", wraps=self.sftp.open) as opened:
            self.prepare_second()
            plan, contents = deploy.load_backup(self.backup2)
            self.assertEqual(deploy.classified_release(plan), {
                "added": [self.new_file], "changed": ["assets/site.css"],
                "removed": [self.obsolete], "unchanged": sorted(unchanged),
            })
            self.assertEqual(set(contents), {deploy.MANIFEST, "assets/site.css", self.new_file, self.obsolete})
            self.assertEqual(set(dict(deploy.regular_files(self.backup2 / "files"))),
                             {deploy.MANIFEST, "assets/site.css", self.obsolete})
            self.assertEqual((self.backup2 / "manifest-after.json").read_bytes(),
                             deploy.release(deploy.file_map(self.second), self.second_commit))
            self.assertEqual(set(deploy.previous_files(contents[deploy.MANIFEST])),
                             deploy.FIXED_FILES | {self.obsolete})
            self.publish_second()
            deploy.finish(self.remote, self.backup2, "after")
            self.assert_release(self.second, self.second_commit)
            self.assertEqual(self.remote.metrics.transfers["content_uploaded"],
                             sum((self.second / path).stat().st_size for path in ("assets/site.css", self.new_file)))
            deploy.restore(self.remote, self.backup2)
            deploy.finish(self.remote, self.backup2, "before")
            self.assert_release(self.first, self.first_commit)
            self.assertFalse((self.root / self.new_file).exists())
            self.assertFalse({str(self.root / path) for path in unchanged} &
                             {call.args[0] for call in opened.call_args_list})
        self.assertEqual(self.remote.metrics.classification,
                         {"added": 1, "changed": 1, "removed": 1, "unchanged": len(unchanged)})
        self.assertGreater(self.remote.metrics.operations["read"], 0)

    def test_metadata_only_publication_and_recovery_transfer_no_content(self):
        self.publish_first()
        checksum = deploy.digest(deploy.release(deploy.file_map(self.first), self.second_commit))
        self.remote.metrics = deploy.DeploymentMetrics()
        deploy.prepare(self.remote, self.first, self.backup2, self.second_commit, checksum, "102", "1")
        plan, contents = deploy.load_backup(self.backup2)
        self.assertEqual(set(contents), {deploy.MANIFEST})
        self.assertEqual(plan["directories"], {})
        deploy.publish(self.remote, self.first, self.backup2, self.second_commit, checksum)
        deploy.finish(self.remote, self.backup2, "after")
        self.assert_release(self.first, self.second_commit)
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)
        self.assertEqual(self.remote.metrics.transfers["content_uploaded"], 0)
        self.assertEqual(self.remote.metrics.transfers["content_downloaded"], 0)
        self.assertEqual(self.remote.metrics.classification["unchanged"], len(deploy.FIXED_FILES) + 1)

    def test_partial_delta_and_retry_never_reads_unchanged_content(self):
        unchanged = self.prepare_mixed_delta()
        with patch.object(self.sftp, "open", wraps=self.sftp.open) as opened:
            self.prepare_second()
            self.sftp.fail_at = str(self.root / self.new_file)
            with self.assertRaisesRegex(OSError, "simulated"):
                self.publish_second()
            self.assertTrue((self.root / deploy.PENDING).is_file())
            self.sftp.fail_at = None
            deploy.restore(self.remote, self.backup2)
            deploy.restore(self.remote, self.backup2)
            deploy.finish(self.remote, self.backup2, "before")
            self.assert_release(self.first, self.first_commit)
            self.publish_second()
            deploy.finish(self.remote, self.backup2, "after")
            self.assert_release(self.second, self.second_commit)
            self.assertFalse({str(self.root / path) for path in unchanged} &
                             {call.args[0] for call in opened.call_args_list})

    def test_legacy_full_backup_and_pending_marker_are_recoverable(self):
        unchanged = self.prepare_mixed_delta()
        self.prepare_second()
        plan_path = self.backup2 / "plan.json"
        plan = json.loads(plan_path.read_bytes())
        del plan["schema"]
        (self.backup2 / "manifest-after.json").unlink()
        for path in unchanged:
            target = self.backup2 / "files" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((self.first / path).read_bytes())
        plan["directories"] = {path: self.remote.directory_present(path)
                               for path in deploy.parent_directories(plan["before"])}
        plan_path.write_bytes(deploy.json_bytes(plan))
        deploy.verify_backup_source(self.backup2, self.second_commit, "102", "1")
        self.publish_second()
        self.assertEqual((self.root / deploy.PENDING).read_bytes(), deploy.transaction_marker(plan))
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assert_release(self.first, self.first_commit)

    def test_delta_rejects_unmanaged_new_asset_and_invalid_intended_manifest(self):
        self.prepare_mixed_delta()
        path = "assets/fonts/future.woff2"
        target = self.second / path
        target.parent.mkdir(parents=True)
        target.write_bytes(b"new font")
        remote_target = self.root / path
        remote_target.parent.mkdir(parents=True)
        remote_target.write_bytes(b"unmanaged font")
        self.digest2 = deploy.digest(deploy.release(deploy.file_map(self.second), self.second_commit))
        with self.assertRaisesRegex(ValueError, "Unmanaged file"):
            self.prepare_second()
        remote_target.unlink()
        self.prepare_second()
        manifest_path = self.backup2 / "manifest-after.json"
        manifest = manifest_path.read_bytes()
        manifest_path.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "intended release manifest"):
            self.publish_second()
        self.assertFalse(remote_target.exists())
        manifest_path.write_bytes(manifest)
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        self.assertEqual(remote_target.read_bytes(), b"new font")
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        self.assertTrue(remote_target.parent.is_dir())
        self.assertFalse(remote_target.exists())

    def test_public_verification_uses_delta_and_canonical_pages(self):
        unchanged = self.prepare_mixed_delta()
        self.prepare_second()
        self.publish_second()
        checks = []

        def fetch(path, *, include_body=False):
            checks.append(path)
            relative = f"{path}index.html" if not path or path.endswith("/") else path
            data = self.remote.read(relative)
            return (integrity.Response(404) if data is None else
                    integrity.Response(200, deploy.digest(data), len(data), data if include_body else None))

        integrity.verify_target_public(self.backup2, "after", fetch)
        self.assertEqual(set(checks), {deploy.MANIFEST, "", "en/", "ru/", self.obsolete, self.new_file, "assets/site.css"})
        self.assertFalse(unchanged & set(checks))
        with patch.object(self.remote, "read", wraps=self.remote.read) as remote_read:
            # A public error for a removed file keeps the operation unfinished.
            with self.assertRaisesRegex(ValueError, "expected HTTP 404"):
                integrity.verify_target_public(self.backup2, "after", lambda path, **kwargs:
                                               integrity.Response(200) if path == self.obsolete else fetch(path, **kwargs))
            self.assertTrue(remote_read.called)
        self.assertTrue((self.root / deploy.PENDING).exists())
        deploy.restore(self.remote, self.backup2)
        checks.clear()
        integrity.verify_target_public(self.backup2, "before", fetch)
        self.assertEqual(set(checks), {deploy.MANIFEST, "", "en/", "ru/", self.obsolete, self.new_file, "assets/site.css"})

    def test_incremental_release_records_follow_verified_publication_and_recovery(self):
        self.prepare_mixed_delta()
        github = self.verified_github()
        records = [github.latest_deployment(integrity.RECORD_ENVIRONMENT)]
        statuses = {44: {"state": "success"}}
        github.latest_deployment.side_effect = lambda environment: {"id": 12} if environment == "production" else records[-1]
        github.latest_status.side_effect = statuses.get

        def api(path, body):
            self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            if path == "deployments":
                identifier = records[-1]["id"] + 1
                record = {"id": identifier, "task": body["task"], "sha": body["ref"],
                          "environment": body["environment"], "payload": body["payload"]}
                records.append(record)
                return record
            self.assertIsNone(self.remote.read(deploy.PENDING))
            identifier = records[-1]["id"]
            self.assertEqual(path, f"deployments/{identifier}/statuses")
            statuses[identifier] = {"state": "success", "environment": body["environment"]}
            return statuses[identifier]

        def fetch(path, *, include_body=False):
            self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            self.assertIsNotNone(self.remote.read(deploy.PENDING))
            relative = f"{path}index.html" if not path or path.endswith("/") else path
            data = self.remote.read(relative)
            if data is None:
                return integrity.Response(404)
            return integrity.Response(200, deploy.digest(data), len(data), data if include_body else None)

        github.api.side_effect = api
        integrity.prepare_release(github, self.remote, self.second, self.backup2,
                                  self.second_commit, self.digest2, "102", "1")
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
        with patch.object(integrity, "fetch_public", side_effect=fetch):
            integrity.publish_release(github, self.remote, self.second, self.backup2,
                                      self.second_commit, self.digest2)
            self.assert_release(self.second, self.second_commit)
            self.assertEqual(records[-1]["payload"]["manifest_sha256"], self.digest2)
            self.assertEqual(records[-1]["sha"], self.second_commit)
            self.assertEqual(statuses[records[-1]["id"]]["state"], "success")
            integrity.restore_release(github, self.remote, self.backup2)
        self.assert_release(self.first, self.first_commit)
        self.assertEqual(records[-1]["payload"]["manifest_sha256"], self.digest1)
        self.assertEqual(records[-1]["sha"], self.first_commit)
        self.assertEqual(statuses[records[-1]["id"]]["state"], "success")
        self.assertEqual(github.api.call_count, 4)

    def test_prepare_and_publish_reject_changed_trusted_record(self):
        self.prepare_mixed_delta()
        github = self.verified_github()
        manifest_path = self.root / deploy.MANIFEST
        original = manifest_path.read_bytes()
        manifest_path.write_bytes(original + b" ")
        with self.assertRaisesRegex(ValueError, "trusted previous release"):
            integrity.prepare_release(github, self.remote, self.second, self.backup2,
                                      self.second_commit, self.digest2, "102", "1")
        self.assertFalse(self.backup2.exists())
        manifest_path.write_bytes(original)
        integrity.prepare_release(github, self.remote, self.second, self.backup2,
                                  self.second_commit, self.digest2, "102", "1")
        github.latest_status.return_value = None
        with self.assertRaisesRegex(ValueError, "incomplete"):
            integrity.publish_release(github, self.remote, self.second, self.backup2,
                                      self.second_commit, self.digest2)
        self.assert_release(self.first, self.first_commit)
        github.api.assert_not_called()

    def test_metrics_combine_preparation_and_publication(self):
        self.prepare_mixed_delta()
        metrics_file = self.directory / "metrics.json"
        self.remote.metrics = deploy.DeploymentMetrics()
        with self.remote.metrics.phase("preparation_backup"):
            self.prepare_second()
        with contextlib.redirect_stdout(io.StringIO()), patch.dict(os.environ, {}, clear=True):
            self.remote.metrics.report("prepare", metrics_file)
        preparation = json.loads(metrics_file.read_bytes())[0]
        self.remote.metrics = deploy.DeploymentMetrics()
        with self.remote.metrics.phase("staging_publish"):
            self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.dict(os.environ, {}, clear=True):
            self.remote.metrics.report("publish", metrics_file)
        summary = json.loads(output.getvalue().split("Production operation summary: ")[1])
        self.assertEqual(summary["commands"], ["prepare", "publish"])
        self.assertEqual(set(summary["phase_seconds"]), {"preparation_backup", "staging_publish", "verification", "finalization"})
        self.assertEqual(summary["sftp_bytes"]["content_uploaded"], self.remote.metrics.transfers["content_uploaded"])
        self.assertEqual(summary["sftp_bytes"]["content_downloaded"],
                         preparation["sftp_bytes"]["content_downloaded"] + self.remote.metrics.transfers["content_downloaded"])
        self.assertEqual(summary["sftp_operation_count"], sum(summary["sftp_operations"].values()))
        self.assertGreaterEqual(summary["total_active_seconds"], summary["script_seconds"])

    def recorded_github(self, backup, state="after", successful=True, schema=integrity.RECORD_SCHEMA):
        github = Mock(spec=integrity.GitHub)
        github.repo = "zhunkoff/world-illustrated"
        payload, source = integrity.record_payload(backup, state, 12, schema)
        records = [{"id": 44, "task": integrity.RECORD_TASK, "sha": payload["commit"] or source,
                    "environment": integrity.RECORD_ENVIRONMENT, "payload": payload}]
        statuses = {44: {"state": "success"}} if successful else {}
        github.latest_deployment.side_effect = lambda environment: {"id": 12} if environment == "production" else records[-1]
        github.latest_status.side_effect = statuses.get

        def api(path, body):
            if path == "deployments":
                identifier = records[-1]["id"] + 1
                record = {"id": identifier, "task": body["task"], "sha": body["ref"],
                          "environment": body["environment"], "payload": body["payload"]}
                records.append(record)
                return record
            identifier = records[-1]["id"]
            self.assertEqual(path, f"deployments/{identifier}/statuses")
            statuses[identifier] = {"state": body["state"], "environment": body["environment"]}
            return statuses[identifier]

        github.api.side_effect = api
        return github, records, statuses

    def fetch_local_public(self, path, *, include_body=False):
        relative = f"{path}index.html" if not path or path.endswith("/") else path
        data = self.remote.read(relative)
        return (integrity.Response(404) if data is None else
                integrity.Response(200, deploy.digest(data), len(data), data if include_body else None))

    def test_restore_rejects_live_manifest_inconsistent_with_verified_release(self):
        self.prepare_mixed_delta()
        self.prepare_second()
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        second_manifest = self.remote.read(deploy.MANIFEST)
        third = self.directory / "third"
        shutil.copytree(self.second, third)
        (third / "robots.txt").write_bytes(b"third release robots")
        commit = "3" * 40
        checksum = deploy.digest(deploy.release(deploy.file_map(third), commit))
        backup3 = self.directory / "backup3"
        deploy.prepare(self.remote, third, backup3, commit, checksum, "103", "1")
        deploy.publish(self.remote, third, backup3, commit, checksum)
        deploy.finish(self.remote, backup3, "after")
        github, records, statuses = self.recorded_github(backup3)
        # Only the manifest has been reverted. The delta in the older backup
        # does not include robots.txt, which belongs to the newer release.
        (self.root / deploy.MANIFEST).write_bytes(second_manifest)
        with self.assertRaisesRegex(ValueError, "trusted previous release"):
            integrity.restore_release(github, self.remote, self.backup2)
        github.api.assert_not_called()
        self.assertEqual(statuses[records[-1]["id"]]["state"], "success")
        self.assertEqual(records[-1]["payload"]["manifest_sha256"], checksum)
        self.assertEqual((self.root / "robots.txt").read_bytes(), b"third release robots")
        self.assertEqual((self.root / "assets/site.css").read_bytes(), (self.second / "assets/site.css").read_bytes())
        self.assertIsNone(self.remote.read(deploy.PENDING))
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
        self.assert_host_preserved()

    def test_restore_rechecks_authorized_manifest_before_recording_mutation(self):
        self.publish_first()
        checksum = deploy.digest(deploy.release(deploy.file_map(self.first), self.second_commit))
        deploy.prepare(self.remote, self.first, self.backup2, self.second_commit, checksum, "102", "1")
        deploy.publish(self.remote, self.first, self.backup2, self.second_commit, checksum)
        deploy.finish(self.remote, self.backup2, "after")
        github, _, _ = self.recorded_github(self.backup2)
        first_manifest = (self.backup2 / "files" / deploy.MANIFEST).read_bytes()
        restore = deploy.restore
        def restore_after_manifest_change(*args, **kwargs):
            (self.root / deploy.MANIFEST).write_bytes(first_manifest)
            return restore(*args, **kwargs)
        with patch.object(deploy, "restore", side_effect=restore_after_manifest_change):
            with self.assertRaisesRegex(ValueError, "transaction state changed during staging"):
                integrity.restore_release(github, self.remote, self.backup2)
        github.api.assert_not_called()
        self.assertIsNone(self.remote.read(deploy.PENDING))
        self.assert_host_preserved()

    def test_ci_publication_and_recovery_records_pin_the_exact_protected_jobs(self):
        self.prepare_mixed_delta()
        github = self.verified_github()
        github.repo = "zhunkoff/world-illustrated"
        records = [github.latest_deployment(integrity.RECORD_ENVIRONMENT)]
        statuses = {44: {"state": "success"}, 12: {"state": "success"}}
        production = {}
        job = {}
        github.latest_deployment.side_effect = lambda environment: production if environment == "production" else records[-1]
        github.latest_status.side_effect = statuses.get
        github.previous_production_attempts.side_effect = lambda anchor, latest: [latest]

        def set_job(identifier, run_id, attempt, job_id, name, commit):
            production.clear()
            production.update(id=identifier, sha=commit, ref="main", environment="production", task="deploy")
            statuses[identifier] = {"state": "in_progress", "environment": "production",
                                    "log_url": f"https://github.com/{github.repo}/actions/runs/{run_id}/job/{job_id}"}
            job.clear()
            job.update(id=job_id, run_id=int(run_id), run_attempt=int(attempt), name=name, head_sha=commit,
                       head_branch="main", status="in_progress", workflow_name="Deploy production")
            return {"GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": attempt, "GITHUB_SHA": commit,
                    "GITHUB_REF": "refs/heads/main", "GITHUB_JOB": name,
                    "GITHUB_WORKFLOW_REF": f"{github.repo}/.github/workflows/deploy.yml@refs/heads/main"}

        def api(path, body=None):
            if path.startswith("actions/jobs/"):
                self.assertEqual(path, f"actions/jobs/{job['id']}")
                return dict(job)
            self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            if path == "deployments":
                identifier = records[-1]["id"] + 1
                record = {"id": identifier, "task": body["task"], "sha": body["ref"],
                          "environment": body["environment"], "payload": body["payload"]}
                records.append(record)
                return record
            identifier = records[-1]["id"]
            self.assertEqual(path, f"deployments/{identifier}/statuses")
            self.assertIsNone(self.remote.read(deploy.PENDING))
            statuses[identifier] = {"state": "success", "environment": body["environment"]}
            return statuses[identifier]

        github.api.side_effect = api
        environment = set_job(13, "102", "1", 123, "deploy", self.second_commit)
        with patch.dict(os.environ, environment, clear=True), patch.object(integrity, "fetch_public", side_effect=self.fetch_local_public):
            integrity.prepare_release(github, self.remote, self.second, self.backup2, self.second_commit, self.digest2, "102", "1")
            integrity.publish_release(github, self.remote, self.second, self.backup2, self.second_commit, self.digest2)
        self.assertEqual(records[-1]["payload"]["production_deployment_id"], 13)
        self.assertEqual(records[-1]["payload"]["operation_run_id"], "102")
        self.assert_release(self.second, self.second_commit)
        statuses[13] = {"state": "success"}
        # The rollback job runs at a newer main commit than its source backup.
        environment = set_job(14, "103", "2", 234, "rollback", "3" * 40)
        with patch.dict(os.environ, environment, clear=True), patch.object(integrity, "fetch_public", side_effect=self.fetch_local_public):
            integrity.restore_release(github, self.remote, self.backup2)
        self.assertEqual(records[-1]["payload"]["production_deployment_id"], 14)
        self.assertEqual(records[-1]["payload"]["operation_run_id"], "103")
        self.assertEqual(records[-1]["payload"]["operation_run_attempt"], "2")
        self.assertEqual(records[-1]["payload"]["backup_run_id"], "102")
        self.assertEqual(records[-1]["payload"]["commit"], self.first_commit)
        self.assert_release(self.first, self.first_commit)
        statuses[14] = {"state": "success"}
        # Recovery must make the next protected deployment eligible to proceed.
        third_commit = "4" * 40
        third_digest = deploy.digest(deploy.release(deploy.file_map(self.first), third_commit))
        backup3 = self.directory / "backup3"
        environment = set_job(15, "104", "1", 345, "deploy", third_commit)
        with patch.dict(os.environ, environment, clear=True), patch.object(integrity, "fetch_public", side_effect=self.fetch_local_public):
            integrity.prepare_release(github, self.remote, self.first, backup3, third_commit, third_digest, "104", "1")
            integrity.publish_release(github, self.remote, self.first, backup3, third_commit, third_digest)
        self.assertEqual(records[-1]["payload"]["production_deployment_id"], 15)
        self.assert_release(self.first, third_commit)

    def test_resume_rejects_replacement_plan_after_marker_removal(self):
        self.prepare_mixed_delta()
        self.prepare_second()
        github, records, statuses = self.recorded_github(self.backup2, successful=False)
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        replacement = self.directory / "replacement"
        deploy.prepare(self.remote, self.second, replacement, self.second_commit, self.digest2, "102", "1")
        original_plan, _ = deploy.load_backup(self.backup2)
        replacement_plan, _ = deploy.load_backup(replacement)
        self.assertNotEqual(deploy.plan_digest(original_plan), deploy.plan_digest(replacement_plan))
        changed = self.root / "assets/site.css"
        original = changed.read_bytes()
        changed.write_bytes(b"unexpected bytes after finalization failure")
        with patch.object(integrity, "fetch_public", side_effect=self.fetch_local_public) as fetch:
            with self.assertRaisesRegex(ValueError, "recovery plan"):
                integrity.resume_release(github, self.remote, replacement, "after", 44)
            fetch.assert_not_called()
            with self.assertRaisesRegex(ValueError, "assets/site.css"):
                integrity.resume_release(github, self.remote, self.backup2, "after", 44)
            github.api.assert_not_called()
            changed.write_bytes(original)
            integrity.resume_release(github, self.remote, self.backup2, "after", 44)
        self.assertEqual(statuses[44]["state"], "success")
        self.assertEqual(records[-1]["payload"]["plan_sha256"], deploy.plan_digest(original_plan))
        self.assert_release(self.second, self.second_commit)

    def test_incomplete_record_requires_its_matching_recovery_plan(self):
        self.prepare_mixed_delta()
        self.prepare_second()
        third = self.directory / "third-backup"
        commit = "3" * 40
        checksum = deploy.digest(deploy.release(deploy.file_map(self.second), commit))
        deploy.prepare(self.remote, self.second, third, commit, checksum, "103", "1")
        for leave_marker in (False, True):
            with self.subTest(leave_marker=leave_marker):
                github, records, statuses = self.recorded_github(self.backup2, successful=False)
                if leave_marker:
                    self.sftp.fail_at = str(self.root / self.new_file)
                    with self.assertRaisesRegex(OSError, "simulated"):
                        self.publish_second()
                    self.sftp.fail_at = None
                    self.assertIsNotNone(self.remote.read(deploy.PENDING))
                with self.assertRaisesRegex(ValueError, "(?i)transaction|recovery plan"):
                    integrity.restore_release(github, self.remote, third)
                github.api.assert_not_called()
                with patch.object(integrity, "fetch_public", side_effect=self.fetch_local_public):
                    integrity.restore_release(github, self.remote, self.backup2)
                self.assert_release(self.first, self.first_commit)
                self.assertEqual(statuses[records[-1]["id"]]["state"], "success")
                self.assertEqual(records[-1]["payload"]["state"], "before")
                self.assertEqual(records[-1]["payload"]["manifest_sha256"], self.digest1)

    def test_incomplete_legacy_record_without_marker_requires_original_archive(self):
        self.prepare_first()
        plan_path = self.backup1 / "plan.json"
        plan = json.loads(plan_path.read_bytes())
        del plan["schema"]
        (self.backup1 / "manifest-after.json").unlink()
        plan_path.write_bytes(deploy.json_bytes(plan))
        deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        deploy.finish(self.remote, self.backup1, "after")
        github, records, statuses = self.recorded_github(self.backup1, successful=False, schema=1)
        github.require_archived_plan.side_effect = ValueError("original authenticated artifact unavailable")
        with self.assertRaisesRegex(ValueError, "original authenticated artifact"):
            integrity.resume_release(github, self.remote, self.backup1, "after", 44)
        github.api.assert_not_called()
        github.require_archived_plan.side_effect = None
        with patch.object(integrity, "fetch_public", side_effect=self.fetch_local_public):
            integrity.resume_release(github, self.remote, self.backup1, "after", 44)
            self.assertEqual(statuses[44]["state"], "success")
            integrity.restore_release(github, self.remote, self.backup1)
        self.assertEqual(github.require_archived_plan.call_count, 2)
        self.assertEqual(records[-1]["payload"]["schema"], integrity.RECORD_SCHEMA)
        self.assertEqual(records[-1]["payload"]["plan_sha256"], deploy.plan_digest(plan))
        self.assertEqual(statuses[records[-1]["id"]]["state"], "success")
        self.assertIsNone(self.remote.read(deploy.MANIFEST))
        self.assertEqual((self.root / "index.html").read_bytes(), self.placeholder)
        self.assert_host_preserved()

    def test_legacy_plan_remains_pinned_after_archive_authentication(self):
        self.prepare_first()
        plan_path = self.backup1 / "plan.json"
        plan = json.loads(plan_path.read_bytes())
        del plan["schema"]
        (self.backup1 / "manifest-after.json").unlink()
        plan_path.write_bytes(deploy.json_bytes(plan))
        deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        deploy.finish(self.remote, self.backup1, "after")
        github, _, _ = self.recorded_github(self.backup1, successful=False, schema=1)
        def replace_verified_plan(*args):
            replacement = json.loads(deploy.json_bytes(plan))
            replacement["directories"]["assets"] = True
            plan_path.write_bytes(deploy.json_bytes(replacement))
            deploy.load_backup(self.backup1)
        with patch.object(integrity, "verify_target_public", side_effect=replace_verified_plan):
            with self.assertRaisesRegex(ValueError, "Recovery plan changed during completion"):
                integrity.resume_release(github, self.remote, self.backup1, "after", 44)
        github.require_archived_plan.assert_called_once_with(plan)
        github.api.assert_not_called()
        self.assert_release(self.first, self.first_commit)

    def test_legacy_record_cannot_authenticate_a_delta_plan(self):
        self.prepare_first()
        with self.assertRaisesRegex(ValueError, "legacy release record cannot authenticate"):
            integrity.record_payload(self.backup1, "after", 12, schema=1)

    def test_legacy_pending_marker_can_be_recovered_before_release_records(self):
        self.prepare_first()
        plan_path = self.backup1 / "plan.json"
        plan = json.loads(plan_path.read_bytes())
        del plan["schema"]
        (self.backup1 / "manifest-after.json").unlink()
        plan_path.write_bytes(deploy.json_bytes(plan))
        deploy.publish(self.remote, self.first, self.backup1, self.first_commit, self.digest1)
        github, records, statuses = self.recorded_github(self.backup1, successful=False, schema=1)
        # No trusted record exists in an interrupted deployment predating #118.
        records.clear()
        github.latest_deployment.side_effect = lambda environment: (
            {"id": 12} if environment == "production" else records[-1] if records else None)
        def api(path, body):
            if path == "deployments":
                record = {"id": 45, "task": body["task"], "sha": body["ref"],
                          "environment": body["environment"], "payload": body["payload"]}
                records.append(record)
                return record
            statuses[45] = {"state": body["state"], "environment": body["environment"]}
            return statuses[45]
        github.api.side_effect = api
        with patch.object(integrity, "fetch_public", side_effect=self.fetch_local_public):
            integrity.restore_release(github, self.remote, self.backup1)
        github.require_archived_plan.assert_not_called()
        self.assertEqual(statuses[45]["state"], "success")
        self.assertIsNone(self.remote.read(deploy.PENDING))
        self.assertIsNone(self.remote.read(deploy.MANIFEST))
        self.assert_host_preserved()

    def test_protected_deployment_id_is_pinned_before_first_live_mutation(self):
        self.prepare_mixed_delta()
        self.prepare_second()
        github = self.verified_github()
        record = github.latest_deployment(integrity.RECORD_ENVIRONMENT)
        production = {"id": 12}
        github.latest_deployment.side_effect = lambda environment: production if environment == "production" else record
        stage_file = self.remote.stage_file
        def stage_and_replace_deployment(path, data):
            stage_file(path, data)
            if path.name == "pending":
                production["id"] = 13
        with patch.object(self.remote, "stage_file", side_effect=stage_and_replace_deployment):
            with self.assertRaisesRegex(ValueError, "changed during the operation"):
                integrity.publish_release(github, self.remote, self.second, self.backup2,
                                          self.second_commit, self.digest2)
        github.api.assert_not_called()
        self.assert_release(self.first, self.first_commit)

    def test_protected_deployment_id_is_rechecked_after_record_creation(self):
        self.prepare_mixed_delta()
        self.prepare_second()
        github = self.verified_github()
        record = github.latest_deployment(integrity.RECORD_ENVIRONMENT)
        production = {"id": 12}
        github.latest_deployment.side_effect = lambda environment: production if environment == "production" else record
        def changed_before_marker(path, body):
            self.assertEqual(path, "deployments")
            self.assertEqual(body["payload"]["production_deployment_id"], 12)
            production["id"] = 13
            return {"id": 45, "task": body["task"], "sha": body["ref"],
                    "environment": body["environment"], "payload": body["payload"]}
        github.api.side_effect = changed_before_marker
        with self.assertRaisesRegex(ValueError, "changed during the operation"):
            integrity.publish_release(github, self.remote, self.second, self.backup2,
                                      self.second_commit, self.digest2)
        self.assertEqual(github.api.call_count, 1)
        self.assert_release(self.first, self.first_commit)

    def test_executable_or_multi_extension_assets_are_rejected_before_publication(self):
        self.publish_first()
        unsafe_paths = ("assets/unexpected.php", "assets/unexpected.php.css", "assets/test.phtml",
                        "assets/test.php7.jpg", "assets/test.cgi", "assets/test.shtml",
                        "assets/.user.ini", "assets/directory.php/safe.css")
        for path in unsafe_paths:
            with self.subTest(path=path):
                target = self.second / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"inert test file")
                with self.assertRaisesRegex(ValueError, "Unexpected site path"):
                    self.prepare_second()
                target.unlink()
                self.assertFalse(self.backup2.exists())
                self.assertFalse((self.root / path).exists())
        for path in ("assets/fonts/future.woff2", "assets/site.abcdef12.min.js",
                     "assets/site.bundle.js.map", "assets/images/icon.svg"):
            self.assertEqual(deploy.site_path(path), path)
        self.assert_release(self.first, self.first_commit)

    def test_recovery_metrics_include_source_verification_and_artifact_handoff(self):
        self.prepare_mixed_delta()
        self.prepare_second()
        self.publish_second()
        deploy.finish(self.remote, self.backup2, "after")
        metrics_file = self.directory / "recovery-metrics.json"
        start = deploy.DeploymentMetrics()
        start.started -= 20
        start.start_recovery(metrics_file)
        # Simulate the interval occupied by GitHub source verification,
        # download and archive verification before the SFTP script starts.
        steps = json.loads(metrics_file.read_text())
        steps[0]["active_seconds"] = 0
        metrics_file.write_bytes(deploy.json_bytes(steps))
        self.remote.metrics = deploy.DeploymentMetrics()
        deploy.restore(self.remote, self.backup2)
        deploy.finish(self.remote, self.backup2, "before")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.dict(os.environ, {}, clear=True):
            self.remote.metrics.report("restore", metrics_file)
        summary = json.loads(output.getvalue().split("Production operation summary: ")[1])
        self.assertEqual(summary["commands"], ["recovery_preparation", "restore"])
        self.assertGreaterEqual(summary["recovery_preparation_seconds"], 20)
        self.assertGreaterEqual(summary["total_active_seconds"], 20)
        self.assertGreaterEqual(summary["phase_seconds"]["preparation_backup"], 20)
        self.assertEqual(summary["artifact_handoff_seconds"], 0)
        self.assertGreater(summary["sftp_operation_count"], 0)

    def test_mismatched_metrics_history_is_rejected_before_connecting(self):
        path = self.directory / "metrics.json"
        deploy.DeploymentMetrics().start_recovery(path)
        args = ["deploy_site.py", "publish", "--repo", "zhunkoff/world-illustrated", "--site", str(self.first),
                "--backup", str(self.backup1), "--commit", self.first_commit, "--artifact-digest", self.digest1,
                "--metrics-file", str(path)]
        with patch("sys.argv", args), patch.object(deploy, "connect") as connect:
            with self.assertRaisesRegex(ValueError, "metrics do not belong"):
                deploy.main()
            connect.assert_not_called()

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
        payload, commit = integrity.record_payload(self.backup2, "after", 12)
        records = [{"id": 44, "task": integrity.RECORD_TASK, "sha": commit, "payload": payload}]
        github.latest_deployment.side_effect = lambda environment: ({"id": 12} if environment == "production"
                                                                    else records[-1])
        github.latest_status.side_effect = lambda identifier: {"state": "success"} if identifier == 44 else None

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
                self.assertEqual(len(records), 2)
                return record
            self.assertEqual(path, "deployments/45/statuses")
            self.assertEqual(body["state"], "success")
            self.assertIsNone(self.remote.read(deploy.PENDING))
            self.assertEqual(deploy.digest(self.remote.read(deploy.MANIFEST)), self.digest1)
            return {"id": 46, "state": "success", "environment": body["environment"]}

        github.api.side_effect = api
        with patch.object(integrity, "verify_target_public") as verify:
            verify.side_effect = lambda *args, **kwargs: self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
            integrity.restore_release(github, self.remote, self.backup2)
            verify.assert_called_once_with(self.backup2, "before")
        self.assertIsNone(self.remote.read(deploy.OPERATION_LOCK))
        self.assert_release(self.first, self.first_commit)
        self.assertEqual(github.api.call_count, 2)

    def test_locked_publish_and_failed_record_completion_can_be_resumed(self):
        self.publish_first()
        self.prepare_second()
        github = self.verified_github()
        production = {"id": 12}
        records = [github.latest_deployment(integrity.RECORD_ENVIRONMENT)]
        github.latest_deployment.side_effect = lambda environment: (production if environment == "production"
                                                                    else records[-1] if records else None)
        github.previous_production_attempts.side_effect = lambda anchor, latest: [latest]
        github.latest_status.side_effect = lambda identifier: (
            {"id": 13, "state": "failure"} if identifier == 13 else
            {"id": 44, "state": "success"} if identifier == 44 else None)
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
        with patch.object(integrity, "verify_target_public") as verify:
            verify.side_effect = lambda *args, **kwargs: self.assertIsNotNone(self.remote.read(deploy.OPERATION_LOCK))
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
        self.assertEqual(records[-1]["payload"]["production_deployment_id"], 12)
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
        github = self.verified_github()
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
        github = self.verified_github()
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
            ("prepare", ["--site", str(self.first), "--commit", self.first_commit,
                         "--artifact-digest", self.digest1, "--run-id", "101", "--run-attempt", "1"],
             "prepare_release", (github, self.remote, self.first, self.backup1, self.first_commit,
                                 self.digest1, "101", "1")),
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
