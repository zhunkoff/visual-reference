"""Cover integrity checks, release records and concurrent publication."""

from hashlib import sha256
import io
import os
import zipfile
import unittest
from unittest.mock import Mock, patch

from scripts import deploy_site as deploy
from scripts import production_integrity as integrity


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.commit = "a" * 40
        self.files = {path: path.encode() for path in deploy.FIXED_FILES | {"assets/future.js"}}
        self.manifest = deploy.json_bytes({"commit": self.commit, "files": {
            path: deploy.digest(data) for path, data in self.files.items()
        }})
        self.github = Mock(spec=integrity.GitHub)
        self.github.repo = "zhunkoff/world-illustrated"
        self.production = {"id": 12}
        self.record = {"id": 34, "task": integrity.RECORD_TASK, "sha": self.commit,
                       "payload": {"schema": 1, "commit": self.commit,
                                   "manifest_sha256": deploy.digest(self.manifest),
                                   "production_deployment_id": self.production["id"]}}
        self.baseline_record = None
        self.github.latest_deployment.side_effect = lambda environment: {
            "production": self.production, integrity.RECORD_ENVIRONMENT: self.record,
            integrity.BASELINE_ENVIRONMENT: self.baseline_record,
        }[environment]
        self.github.latest_status.return_value = {"id": 56, "state": "success"}
        self.github.previous_production_attempts.side_effect = lambda anchor, latest: [latest]
        self.responses = {deploy.MANIFEST: self.response(self.manifest),
                          deploy.PENDING: integrity.Response(404),
                          deploy.OPERATION_LOCK: integrity.Response(404)}
        self.responses.update({path: self.response(data) for path, data in self.files.items()})
        self.fetch = Mock(side_effect=lambda path, **kwargs: self.responses.get(path, integrity.Response(404)))

    @staticmethod
    def response(data):
        return integrity.Response(200, sha256(data).hexdigest(), len(data), data)

    def audit(self):
        return integrity.audit(self.github, workers=2, fetch=self.fetch)

    def update_manifest(self, data):
        self.record["payload"]["manifest_sha256"] = deploy.digest(data)
        self.responses[deploy.MANIFEST] = self.response(data)

    def test_release_http_checks_retry_transient_failures(self):
        ok = integrity.Response(200, deploy.digest(b"file"), 4)
        with (patch.object(integrity, "fetch_public", side_effect=[integrity.Response(503),
                                                                   integrity.Response(None), ok]) as fetch,
              patch.object(integrity.time, "sleep") as sleep):
            self.assertEqual(integrity.fetch_release("assets/site.css"), ok)
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual([call.args for call in sleep.call_args_list], [(1,), (2,)])
        with (patch.object(integrity, "fetch_public", return_value=integrity.Response(404)) as fetch,
              patch.object(integrity.time, "sleep") as sleep):
            self.assertEqual(integrity.fetch_release("removed").status, 404)
            fetch.assert_called_once()
            sleep.assert_not_called()

    def test_checks_every_file_and_reports_total(self):
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.mismatches, ())
        self.assertEqual(result.files, len(self.files))
        self.assertEqual(result.downloaded, 2 * len(self.manifest) + sum(map(len, self.files.values())))
        self.assertEqual(result.release.commit, self.commit)
        self.assertEqual({call.args[0] for call in self.fetch.call_args_list},
                         self.files.keys() | {deploy.MANIFEST, deploy.PENDING, deploy.OPERATION_LOCK})

    def test_audit_accepts_new_release_record_with_plan_binding(self):
        self.record["payload"].update(schema=integrity.RECORD_SCHEMA, plan_sha256="a" * 64)
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.mismatches, ())
        del self.record["payload"]["plan_sha256"]
        self.assertIn("Invalid trusted recovery plan identity", self.audit().inconclusive)

    def test_inventory_is_defined_by_the_recorded_release(self):
        # A restored or future release can have different asset paths than the
        # current build, while the verified manifest still defines its inventory.
        self.update_manifest(deploy.json_bytes({"commit": self.commit, "files": {
            "assets/site.abc123.js": deploy.digest(b"script"), "index.html": deploy.digest(b"page")
        }}))
        self.responses.update({"assets/site.abc123.js": self.response(b"script"),
                               "index.html": self.response(b"page")})
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.files, 2)
        self.assertEqual(result.mismatches, ())

    def test_reports_missing_error_and_changed_content(self):
        self.responses["robots.txt"] = integrity.Response(404)
        self.responses["sitemap.xml"] = integrity.Response(503)
        self.responses["assets/site.css"] = self.response(b"modified")
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.files, len(self.files))
        self.assertEqual(len(result.mismatches), 3)
        self.assertIn("assets/site.css: expected SHA-256", result.mismatches[0])
        self.assertIn(deploy.digest(b"modified"), result.mismatches[0])
        self.assertEqual(result.mismatches[1:], ("robots.txt: HTTP 404", "sitemap.xml: HTTP 503"))
        with patch("builtins.print"):
            self.assertEqual(integrity.report(result, 1), 1)

    def test_manifest_digest_mismatch_is_failure_when_stable(self):
        self.responses[deploy.MANIFEST] = self.response(b"not the expected manifest")
        result = self.audit()
        self.assertEqual(result.files, 0)
        self.assertIsNone(result.inconclusive)
        self.assertIn("Manifest SHA-256 mismatch", result.mismatches[0])

    def test_persistent_site_outage_fails_instead_of_deferring(self):
        self.fetch.side_effect = lambda path, **kwargs: integrity.Response(503)
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.files, 0)
        self.assertEqual(set(result.mismatches), {f"{path}: HTTP 503" for path in (
            deploy.PENDING, deploy.OPERATION_LOCK, deploy.MANIFEST)})
        with patch("builtins.print"):
            self.assertEqual(integrity.report(result, 1), 1)

    def test_site_wide_soft_404_does_not_appear_to_be_an_active_transaction(self):
        self.fetch.side_effect = lambda path, **kwargs: self.response(b"<html>not found</html>")
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(len(result.mismatches), 3)
        self.assertTrue(any("Manifest SHA-256 mismatch" in problem for problem in result.mismatches))

    def test_first_manifest_http_error_does_not_imply_release_change(self):
        def fetch(path, **kwargs):
            if path == deploy.MANIFEST and sum(call.args[0] == path for call in self.fetch.call_args_list) == 1:
                return integrity.Response(503)
            return self.responses[path]
        self.fetch.side_effect = fetch
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.mismatches, (f"{deploy.MANIFEST}: HTTP 503",))

    def test_final_manifest_http_error_preserves_detected_missing_file(self):
        self.responses["robots.txt"] = integrity.Response(404)

        def fetch(path, **kwargs):
            if path == deploy.MANIFEST and sum(call.args[0] == path for call in self.fetch.call_args_list) == 2:
                return integrity.Response(503)
            return self.responses[path]
        self.fetch.side_effect = fetch
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.files, len(self.files))
        self.assertEqual(result.mismatches, ("robots.txt: HTTP 404", f"{deploy.MANIFEST}: HTTP 503"))

    def test_manifest_validation_rejects_wrong_commit_and_unsafe_paths(self):
        files = {path: deploy.digest(data) for path, data in self.files.items()}
        invalid = [deploy.json_bytes({"commit": "b" * 40, "files": files}),
                   deploy.json_bytes({"commit": self.commit, "files": {}}),
                   b'{"commit": "one", "commit": "two", "files": {}}']
        for path in ("../secret", "//host/file", "assets/%2e%2e/secret", "assets/file?query",
                     "assets/file# fragment", "assets/.hidden", "assets//file", "assets\\file"):
            invalid.append(deploy.json_bytes({"commit": self.commit, "files": files | {path: "a" * 64}}))
        for data in invalid:
            with self.subTest(data=data[:100]):
                self.update_manifest(data)
                result = self.audit()
                self.assertIsNone(result.inconclusive)
                self.assertEqual(result.files, 0)
                self.assertEqual(len(result.mismatches), 1)

    def test_pending_marker_and_active_workflow_defer(self):
        self.responses[deploy.PENDING] = self.response(b"pending")
        result = self.audit()
        self.assertIn("transaction marker", result.inconclusive)
        self.assertEqual(result.files, 0)
        self.responses[deploy.PENDING] = integrity.Response(404)
        self.responses[deploy.OPERATION_LOCK] = self.response(b"locked")
        result = self.audit()
        self.assertIn(deploy.OPERATION_LOCK, result.inconclusive)
        self.assertEqual(result.files, 0)
        self.github.require_idle.side_effect = integrity.Inconclusive("Production workflow is in_progress")
        result = self.audit()
        self.assertIn("in_progress", result.inconclusive)
        self.assertEqual(result.files, 0)
        with patch("builtins.print"):
            self.assertEqual(integrity.report(result, 1), 2)

    def test_incomplete_latest_record_does_not_fall_back_to_old_release(self):
        self.github.latest_status.return_value = None
        self.assertIn("incomplete", self.audit().inconclusive)
        self.github.latest_status.return_value = {"id": 56, "state": "failure"}
        self.assertIn("incomplete", self.audit().inconclusive)
        self.fetch.assert_not_called()

    def test_detects_completed_release_change_even_with_same_manifest(self):
        later = self.record | {"id": 35}
        self.github.latest_deployment.side_effect = [self.production, self.record, self.production, later]
        self.responses["robots.txt"] = integrity.Response(404)
        result = self.audit()
        self.assertIn("record changed", result.inconclusive)
        self.assertEqual(result.mismatches, ())

    def test_detects_manifest_change_and_pending_marker_after_scan(self):
        def changed(path, **kwargs):
            if path == deploy.MANIFEST and kwargs:
                if sum(call.args[0] == deploy.MANIFEST for call in self.fetch.call_args_list) == 2:
                    return self.response(b"other manifest")
            return self.responses[path]
        self.fetch.side_effect = changed
        self.assertIn("manifest changed", self.audit().inconclusive)

        def pending(path, **kwargs):
            if path == deploy.PENDING and sum(call.args[0] == deploy.PENDING for call in self.fetch.call_args_list) == 2:
                return self.response(b"pending")
            return self.responses.get(path, integrity.Response(404))
        self.fetch.reset_mock()
        self.fetch.side_effect = pending
        self.assertIn("transaction marker", self.audit().inconclusive)

    def test_audit_requires_registered_baseline_record(self):
        self.record = None
        self.production = {"id": integrity.BASELINE_DEPLOYMENT, "sha": integrity.BASELINE_COMMIT}
        self.github.latest_status.return_value = {"id": integrity.BASELINE_STATUS, "state": "success"}
        with self.assertRaisesRegex(integrity.Inconclusive, "no registered manifest record"):
            integrity.active_release(self.github)
        self.baseline_record = {"id": 45, "task": integrity.RECORD_TASK, "sha": integrity.BASELINE_COMMIT,
                                "payload": {"schema": 1, "commit": integrity.BASELINE_COMMIT,
                                            "manifest_sha256": integrity.BASELINE_DIGEST,
                                            "production_deployment_id": integrity.BASELINE_DEPLOYMENT}}
        release = integrity.active_release(self.github)
        self.assertEqual(release.record_id, 45)
        self.assertEqual(release.commit, integrity.BASELINE_COMMIT)
        self.assertEqual(release.manifest_sha256, integrity.BASELINE_DIGEST)
        self.production = {"id": 999, "sha": integrity.BASELINE_COMMIT}
        with self.assertRaises(integrity.Inconclusive):
            integrity.active_release(self.github)

    def current_job(self, commit):
        environment = {"GITHUB_RUN_ID": "102", "GITHUB_RUN_ATTEMPT": "2", "GITHUB_SHA": commit,
                       "GITHUB_REF": "refs/heads/main", "GITHUB_JOB": "deploy",
                       "GITHUB_WORKFLOW_REF": f"{self.github.repo}/.github/workflows/deploy.yml@refs/heads/main"}
        self.production = {"id": 13, "sha": commit, "ref": "main", "environment": "production", "task": "deploy"}
        status = {"id": 57, "state": "in_progress", "environment": "production",
                  "log_url": f"https://github.com/{self.github.repo}/actions/runs/102/job/123"}
        self.github.latest_status.side_effect = lambda identifier: (
            status if identifier == 13 else {"id": 56, "state": "success"})
        job = {"id": 123, "run_id": 102, "run_attempt": 2, "name": "deploy", "head_sha": commit,
               "head_branch": "main", "status": "in_progress", "workflow_name": "Deploy production"}
        self.github.api.return_value = job
        return environment, status, job

    def authorize_previous(self, manifest):
        production_id = integrity.protected_production_id(self.github, "deploy")
        integrity.require_previous_release(self.github, manifest, production_id,
                                           integrity.latest_release_snapshot(self.github))

    def test_previous_release_authenticates_manifest_and_current_production_attempt(self):
        environment, _, _ = self.current_job("b" * 40)
        with patch.dict(os.environ, environment, clear=True):
            self.authorize_previous(self.manifest)
            self.github.api.assert_called_with("actions/jobs/123")
            self.github.previous_production_attempts.return_value = [13, 14]
            self.github.previous_production_attempts.side_effect = None
            with self.assertRaises(integrity.Inconclusive):
                self.authorize_previous(self.manifest)
            self.github.previous_production_attempts.return_value = [13]
            with self.assertRaisesRegex(ValueError, "trusted previous release"):
                self.authorize_previous(self.manifest + b" ")
            with self.assertRaisesRegex(ValueError, "trusted previous release"):
                self.authorize_previous(None)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(integrity.Inconclusive):
                self.authorize_previous(self.manifest)

    def test_protected_deployment_rejects_another_run_job_attempt_and_changed_id(self):
        environment, status, job = self.current_job("b" * 40)
        with patch.dict(os.environ, environment, clear=True):
            self.assertEqual(integrity.protected_production_id(self.github, "deploy"), 13)
            original_url = status["log_url"]
            status["log_url"] = original_url.replace("/102/", "/101/")
            with self.assertRaisesRegex(ValueError, "different workflow run"):
                self.authorize_previous(self.manifest)
            status["log_url"] = original_url
            for key, wrong in (("run_attempt", 1), ("run_id", 101), ("name", "rollback"),
                               ("head_sha", "c" * 40), ("status", "completed")):
                original = job[key]
                job[key] = wrong
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "different workflow job or attempt"):
                    self.authorize_previous(self.manifest)
                job[key] = original
            self.production["sha"] = "c" * 40
            with self.assertRaisesRegex(ValueError, "identity does not match"):
                self.authorize_previous(self.manifest)
            self.production["sha"] = environment["GITHUB_SHA"]
            self.production["id"] = 14
            self.github.latest_status.side_effect = None
            self.github.latest_status.return_value = status
            with self.assertRaisesRegex(ValueError, "changed during the operation"):
                integrity.require_same_production(self.github, 13, "deploy")

    def test_previous_release_rejects_unrecorded_and_unfinished_release(self):
        self.github.latest_status.return_value = None
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.authorize_previous(self.manifest)
        self.record = None
        with self.assertRaisesRegex(ValueError, "no trusted release record"):
            self.authorize_previous(self.manifest)
        self.github.latest_status.return_value = {"state": "success"}
        with self.assertRaises(integrity.Inconclusive):
            self.authorize_previous(None)
        self.production = None
        self.authorize_previous(None)

    def test_previous_release_uses_registered_baseline_or_restored_prepublication_state(self):
        self.baseline_record = self.record
        self.record = None
        self.authorize_previous(self.manifest)
        self.record = {**self.baseline_record, "payload": {
            **self.baseline_record["payload"], "commit": None, "manifest_sha256": None}}
        self.authorize_previous(None)
        with self.assertRaisesRegex(ValueError, "trusted previous release"):
            self.authorize_previous(self.manifest)

    def test_first_protected_publication_requires_no_earlier_successful_release(self):
        self.record = None
        environment, _, _ = self.current_job("b" * 40)
        with patch.dict(os.environ, environment, clear=True):
            self.authorize_previous(None)
            self.github.previous_production_attempts.return_value = [13, 12]
            self.github.previous_production_attempts.side_effect = None
            with self.assertRaises(integrity.Inconclusive):
                self.authorize_previous(None)

    def test_first_publication_history_without_anchor_traverses_all_attempts(self):
        github = integrity.GitHub("zhunkoff/world-illustrated")
        with patch.object(github, "api", return_value=[{"id": 13}, {"id": 12}]):
            self.assertEqual(list(github.previous_production_attempts(None, 13)), [13, 12])
            with self.assertRaises(integrity.Inconclusive):
                list(github.previous_production_attempts(11, 13))

    def test_legacy_record_authentication_verifies_original_archive_and_plan(self):
        github = integrity.GitHub("zhunkoff/world-illustrated")
        plan = {"commit": self.commit, "run_id": "101", "run_attempt": "1"}
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as saved:
            saved.writestr("plan.json", deploy.json_bytes(plan))
        zip_data = archive.getvalue()
        artifact = {"id": 18, "name": "production-backup-1", "expired": False,
                    "digest": f"sha256:{deploy.digest(zip_data)}"}
        run = {"id": 101, "head_sha": self.commit, "head_branch": "main", "path": ".github/workflows/deploy.yml",
               "event": "workflow_dispatch", "head_repository": {"full_name": github.repo}}
        def api(path):
            return run if path == "actions/runs/101" else {"total_count": 1, "artifacts": [artifact]}
        def download(command, *, stdout, **kwargs):
            self.assertEqual(command[-1], f"repos/{github.repo}/actions/artifacts/18/zip")
            stdout.write(zip_data)
        with patch.object(github, "api", side_effect=api), patch.object(integrity.subprocess, "run", side_effect=download):
            github.require_archived_plan(plan)
            with self.assertRaisesRegex(ValueError, "differs from the original authenticated artifact"):
                github.require_archived_plan({**plan, "directories": {}})
            artifact["digest"] = "sha256:" + "a" * 64
            with self.assertRaisesRegex(ValueError, "archive checksum mismatch"):
                github.require_archived_plan(plan)
            artifact["expired"] = True
            with self.assertRaisesRegex(ValueError, "invalid original artifact identity"):
                github.require_archived_plan(plan)

    def test_baseline_registration_verifies_backup_and_public_site_before_status(self):
        self.record = None
        self.production = {"id": integrity.BASELINE_DEPLOYMENT, "sha": self.commit}
        plan = {"run_id": integrity.BASELINE_RUN, "run_attempt": integrity.BASELINE_ATTEMPT}
        statuses = {integrity.BASELINE_DEPLOYMENT: {"id": integrity.BASELINE_STATUS, "state": "success"}}
        self.github.latest_status.side_effect = statuses.get

        def api(path, body):
            if path == "deployments":
                self.assertEqual(body["environment"], integrity.BASELINE_ENVIRONMENT)
                self.baseline_record = {"id": 45, "task": body["task"], "sha": body["ref"],
                                        "environment": body["environment"], "payload": body["payload"]}
                return self.baseline_record
            self.assertEqual(path, "deployments/45/statuses")
            statuses[45] = {"id": 46, "state": body["state"], "environment": body["environment"]}
            return statuses[45]

        self.github.api.side_effect = api
        checksum = deploy.digest(self.manifest)
        with (patch.object(integrity, "BASELINE_COMMIT", self.commit),
              patch.object(integrity, "BASELINE_DIGEST", checksum),
              patch.object(integrity, "target_release", return_value=(plan, self.commit, checksum)),
              patch("builtins.print")):
            self.responses["robots.txt"] = integrity.Response(404)
            with self.assertRaisesRegex(ValueError, "must pass the full audit"):
                integrity.register_baseline(self.github, "backup", self.fetch)
            self.github.api.assert_not_called()
            self.responses["robots.txt"] = self.response(self.files["robots.txt"])
            self.assertEqual(integrity.register_baseline(self.github, "backup", self.fetch), 45)
            self.assertEqual(self.github.api.call_count, 2)
            self.assertEqual(integrity.register_baseline(self.github, "backup", self.fetch), 45)
            self.assertEqual(self.github.api.call_count, 2)
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.mismatches, ())
        self.assertEqual(result.release.record_id, 45)
        self.assertEqual(result.release.manifest_sha256, checksum)

    def test_rollback_to_before_first_release_is_inconclusive(self):
        self.record["payload"].update(commit=None, manifest_sha256=None)
        self.assertIn("before the first managed release", self.audit().inconclusive)

    def test_new_unrecorded_production_deployment_is_inconclusive(self):
        self.production = {"id": 13}
        self.assertIn("no matching trusted release record", self.audit().inconclusive)

    def test_failed_attempt_before_release_record_preserves_verified_release(self):
        self.production = {"id": 13}
        self.github.latest_status.side_effect = lambda identifier: (
            {"id": 57, "state": "failure"} if identifier == 13 else {"id": 56, "state": "success"})
        result = self.audit()
        self.assertIsNone(result.inconclusive)
        self.assertEqual(result.mismatches, ())
        self.assertEqual(result.release.record_id, self.record["id"])

    def test_record_uses_restored_commit_and_is_only_completed_for_same_operation(self):
        plan = {"commit": "b" * 40, "run_id": "101", "run_attempt": "1"}
        with patch.object(integrity, "target_release", return_value=(plan, self.commit, "c" * 64)):
            def api(path, body):
                if path == "deployments":
                    return {"id": 45, "task": body["task"], "sha": body["ref"],
                            "environment": body["environment"], "payload": body["payload"]}
                return {"id": 46, "state": body["state"], "environment": body["environment"]}
            self.github.api.side_effect = api
            self.assertEqual(integrity.begin_record(self.github, "backup", "before", 12, plan), 45)
            path, data = self.github.api.call_args.args
            self.assertEqual(path, "deployments")
            self.assertEqual(data["ref"], self.commit)
            self.assertFalse(data["auto_merge"])
            self.assertEqual(data["required_contexts"], [])
            self.assertEqual(data["payload"]["commit"], self.commit)
            self.assertEqual(data["payload"]["manifest_sha256"], "c" * 64)
            self.assertEqual(data["payload"]["plan_sha256"], deploy.plan_digest(plan))
            self.assertEqual(data["payload"]["schema"], integrity.RECORD_SCHEMA)
            self.record = {"id": 45, "task": integrity.RECORD_TASK, "sha": self.commit,
                           "payload": data["payload"]}
            self.github.latest_status.return_value = None
            integrity.complete_record(self.github, "backup", "before", 45)
            path, status = self.github.api.call_args.args
            self.assertEqual(path, "deployments/45/statuses")
            self.assertEqual(status["state"], "success")
            self.github.api.reset_mock()
            self.production = {"id": 13}
            self.github.latest_status.side_effect = lambda identifier: (
                {"id": 57, "state": "failure"} if identifier == 13 else None)
            integrity.complete_record(self.github, "backup", "before", 45)
            self.assertEqual(self.github.api.call_args.args[0], "deployments/45/statuses")
            self.assertEqual(self.record["payload"]["production_deployment_id"], 12)
            self.github.api.reset_mock()
            self.github.latest_status.side_effect = lambda identifier: {"id": 58, "state": "success"}
            with self.assertRaises(integrity.Inconclusive):
                integrity.complete_record(self.github, "backup", "before", 45)
            self.github.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
