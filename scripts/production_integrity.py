"""Record verified production releases and audit the public site over HTTPS."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

if __package__:
    from . import deploy_site as deploy
else:
    import deploy_site as deploy


RECORD_ENVIRONMENT = "production-release"
BASELINE_ENVIRONMENT = "production-release-baseline"
RECORD_TASK = "production-integrity"
RECORD_SCHEMA = 2
# Initial release verified against production-backup-1 of successful run
# 51781526991, before the durable release records were introduced.
BASELINE_DEPLOYMENT = 8842868888
BASELINE_STATUS = 25816419423
BASELINE_RUN = "51781526991"
BASELINE_ATTEMPT = "1"
BASELINE_COMMIT = "8496f493da021f8f3289eebb9c9769e4dcfd9913"
BASELINE_DIGEST = "43741ea1c3e9c631b75eb245e663c33b0ee927305c3dc8e8386b713225fd4d4e"
ACTIVE_STATUSES = ("queued", "requested", "waiting", "pending", "in_progress")
PATH_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class Inconclusive(Exception):
    """The active release cannot be established throughout the audit."""


class GitHub:
    def __init__(self, repo):
        self.repo = repo

    def api(self, path, body=None):
        command = ["gh", "api", "--method", "GET" if body is None else "POST",
                   "-H", "Cache-Control: no-cache", f"repos/{self.repo}/{path}"]
        if body is not None:
            command.extend(["--input", "-"])
        result = subprocess.run(command, input=None if body is None else json.dumps(body),
                                text=True, capture_output=True, check=True, timeout=60)
        return json.loads(result.stdout)

    def latest_deployment(self, environment):
        deployments = self.api(f"deployments?environment={environment}&per_page=1")
        return deployments[0] if deployments else None

    def latest_status(self, deployment_id):
        statuses = self.api(f"deployments/{deployment_id}/statuses?per_page=1")
        return statuses[0] if statuses else None

    def previous_production_attempts(self, anchor, latest):
        """Find attempts after the release's protected production deployment."""
        page = 1
        while True:
            records = self.api(f"deployments?environment=production&per_page=100&page={page}")
            if page == 1 and (not records or records[0]["id"] != latest):
                raise Inconclusive("The production deployment history changed during verification")
            for record in records:
                if record["id"] == anchor:
                    return
                yield record["id"]
            if len(records) < 100:
                if anchor is None:
                    return
                raise Inconclusive("The trusted release's production deployment is missing")
            page += 1

    def require_archived_plan(self, plan):
        """Authenticate a legacy plan when its old record lacks a plan digest."""
        run_id, attempt = plan["run_id"], plan["run_attempt"]
        run = self.api(f"actions/runs/{run_id}")
        if (run.get("id") != int(run_id) or run.get("head_sha") != plan["commit"]
                or run.get("head_branch") != "main" or run.get("path") != ".github/workflows/deploy.yml"
                or run.get("event") not in {"workflow_dispatch", "push"}
                or (run.get("head_repository") or {}).get("full_name") != self.repo):
            raise ValueError("Legacy recovery backup does not match the source deployment run")
        name = f"production-backup-{attempt}"
        response = self.api(f"actions/runs/{run_id}/artifacts?name={name}")
        if response.get("total_count") != 1 or len(response.get("artifacts", [])) != 1:
            raise ValueError("Cannot authenticate legacy recovery plan: its original artifact is unavailable")
        artifact = response["artifacts"][0]
        artifact_digest = artifact.get("digest") or ""
        if (artifact.get("name") != name or artifact.get("expired") is not False
                or type(artifact.get("id")) is not int or artifact["id"] <= 0
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest)):
            raise ValueError("Cannot authenticate legacy recovery plan: invalid original artifact identity")
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["gh", "api", f"repos/{self.repo}/actions/artifacts/{artifact['id']}/zip"],
                           stdout=archive, stderr=subprocess.PIPE, check=True, timeout=300)
            archive.seek(0)
            checksum = sha256()
            while chunk := archive.read(1024 * 1024):
                checksum.update(chunk)
            if f"sha256:{checksum.hexdigest()}" != artifact_digest:
                raise ValueError("Legacy recovery archive checksum mismatch")
            archive.seek(0)
            with zipfile.ZipFile(archive) as saved:
                if saved.namelist().count("plan.json") != 1:
                    raise ValueError("Invalid legacy recovery archive plan")
                original = json.loads(saved.read("plan.json"), object_pairs_hook=deploy.unique_object)
            if deploy.plan_digest(original) != deploy.plan_digest(plan):
                raise ValueError("Legacy recovery plan differs from the original authenticated artifact")

    def require_idle(self):
        for status in ACTIVE_STATUSES:
            runs = self.api(f"actions/workflows/deploy.yml/runs?branch=main&status={status}&per_page=1")
            if runs["total_count"]:
                raise Inconclusive(f"Production workflow is {status} (run {runs['workflow_runs'][0]['id']})")


def deployment_id(deployment):
    return deployment["id"] if deployment is not None else None


def deployment_payload(record):
    payload = record["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload, object_pairs_hook=deploy.unique_object)
    if not isinstance(payload, dict):
        raise ValueError("Invalid production deployment payload")
    return payload


def require_recorded_production(github, anchor, latest, current=None):
    if anchor == latest:
        return
    # A rejected or failed job that never reached begin() has no release
    # record. It cannot replace the last verified release. A pending marker
    # or a newer release record is checked independently by the auditor.
    if latest is None:
        raise Inconclusive("The latest production deployment has no matching trusted release record")
    for attempt in github.previous_production_attempts(anchor, latest):
        if attempt == current:
            continue
        status = github.latest_status(attempt)
        if status is None or status["state"] not in {"failure", "error"}:
            raise Inconclusive(f"Production deployment {attempt} has no matching trusted release record")


def target_release(backup, state):
    plan, contents = deploy.load_backup(backup)
    checksum = plan[state][deploy.MANIFEST]
    commit = plan["commit"] if state == "after" else None
    if state == "before" and checksum is not None:
        commit = json.loads(contents[deploy.MANIFEST])["commit"]
    return plan, commit, checksum


def target_record_payload(plan, commit, checksum, state, production_id, schema):
    payload = {
        "schema": schema,
        "commit": commit,
        "manifest_sha256": checksum,
        "state": state,
        "backup_run_id": plan["run_id"],
        "backup_run_attempt": plan["run_attempt"],
        "operation_run_id": os.environ.get("GITHUB_RUN_ID"),
        "operation_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "production_deployment_id": production_id,
    }
    if schema == RECORD_SCHEMA:
        payload["plan_sha256"] = deploy.plan_digest(plan)
    elif schema != 1 or plan.get("schema") == deploy.DELTA_SCHEMA:
        raise ValueError("A legacy release record cannot authenticate an incremental recovery plan")
    return payload


def record_payload(backup, state, production_id, schema=RECORD_SCHEMA):
    plan, commit, checksum = target_release(backup, state)
    return target_record_payload(plan, commit, checksum, state, production_id, schema), plan["commit"]


def create_record(github, environment, payload, source_commit):
    commit = payload["commit"] or source_commit
    record = github.api("deployments", {
        "ref": commit,
        "task": RECORD_TASK,
        "environment": environment,
        "description": "Production release verification record",
        "auto_merge": False,
        "required_contexts": [],
        "production_environment": False,
        "payload": payload,
    })
    if (not isinstance(record.get("id"), int) or record["id"] <= 0
            or record.get("task") != RECORD_TASK or record.get("environment") != environment
            or record.get("sha") != commit or deployment_payload(record) != payload):
        raise ValueError("GitHub returned a deployment record with an unexpected identity")
    return record


def begin_record(github, backup, state, production_id, plan):
    payload, source_commit = record_payload(backup, state, production_id)
    if payload["plan_sha256"] != deploy.plan_digest(plan):
        raise ValueError("Recovery plan changed before starting the transaction")
    record = create_record(github, RECORD_ENVIRONMENT, payload, source_commit)
    # Creating the record itself is the durable in-progress indication, even
    # if the runner is interrupted before it can post a deployment status.
    return record["id"]


def mark_record_verified(github, environment, record_id, payload):
    status = {
        "state": "success", "environment": environment,
        "description": "Publication or recovery verified; transaction completed",
        "auto_inactive": False,
    }
    if payload.get("operation_run_id"):
        status["log_url"] = f"https://github.com/{github.repo}/actions/runs/{payload['operation_run_id']}"
    recorded = github.api(f"deployments/{record_id}/statuses", status)
    if recorded.get("state") != "success" or recorded.get("environment") != environment:
        raise ValueError("GitHub did not acknowledge the successful release status")


def trusted_payload(record):
    payload = deployment_payload(record)
    if (record.get("task") != RECORD_TASK or type(payload.get("schema")) is not int
            or payload["schema"] not in {1, RECORD_SCHEMA}
            or not {"production_deployment_id", "commit", "manifest_sha256"} <= payload.keys()):
        raise ValueError("Invalid trusted production release record")
    production_id = payload["production_deployment_id"]
    if production_id is not None and (type(production_id) is not int or production_id <= 0):
        raise ValueError("Invalid trusted production deployment identity")
    if payload["schema"] == RECORD_SCHEMA:
        plan_hash = payload.get("plan_sha256")
        if not isinstance(plan_hash, str) or not deploy.DIGEST.fullmatch(plan_hash):
            raise ValueError("Invalid trusted recovery plan identity")
    if not isinstance(record.get("sha"), str) or not deploy.SHA.fullmatch(record["sha"]):
        raise ValueError("Invalid trusted production source commit")
    commit, checksum = payload["commit"], payload["manifest_sha256"]
    if commit is not None or checksum is not None:
        if (not isinstance(commit, str) or not deploy.SHA.fullmatch(commit) or record["sha"] != commit
                or not isinstance(checksum, str) or not deploy.DIGEST.fullmatch(checksum)):
            raise ValueError("Invalid trusted production release identity")
    return payload


def latest_release_snapshot(github):
    record = github.latest_deployment(RECORD_ENVIRONMENT)
    if record is None:
        record = github.latest_deployment(BASELINE_ENVIRONMENT)
    return record, github.latest_status(record["id"]) if record is not None else None


def matching_record_payload(record, backup, state, previous_operation=False):
    recorded = trusted_payload(record)
    plan, commit, checksum = target_release(backup, state)
    payload = target_record_payload(plan, commit, checksum, state, recorded["production_deployment_id"], recorded["schema"])
    if payload["operation_run_id"] is None or previous_operation:
        payload["operation_run_id"] = recorded.get("operation_run_id")
        payload["operation_run_attempt"] = recorded.get("operation_run_attempt")
    if recorded != payload or record["sha"] != (payload["commit"] or plan["commit"]):
        raise ValueError("Production operation no longer matches the latest release record or recovery plan")
    return payload, plan


def require_record_for_completion(github, backup, state, record_id, expected_plan=None):
    record = github.latest_deployment(RECORD_ENVIRONMENT)
    if deployment_id(record) != record_id:
        raise ValueError("Production operation no longer matches the latest release record")
    payload, plan = matching_record_payload(record, backup, state)
    if expected_plan is not None and plan != expected_plan:
        raise ValueError("Recovery plan changed during completion")
    require_recorded_production(github, payload["production_deployment_id"],
                                deployment_id(github.latest_deployment("production")))
    return payload, plan


def complete_record(github, backup, state, record_id, expected_plan=None):
    payload, _ = require_record_for_completion(github, backup, state, record_id, expected_plan)
    status = github.latest_status(record_id)
    if status is None or status["state"] != "success":
        mark_record_verified(github, RECORD_ENVIRONMENT, record_id, payload)


def protected_production_id(github, job_name):
    """Resolve the exact protected deployment of this run, attempt and job."""
    production = github.latest_deployment("production")
    identifier = deployment_id(production)
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not run_id:
        return identifier
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
    commit = os.environ.get("GITHUB_SHA")
    deploy.validate_run(run_id, attempt)
    if (os.environ.get("GITHUB_REF") != "refs/heads/main"
            or os.environ.get("GITHUB_JOB") != job_name
            or os.environ.get("GITHUB_WORKFLOW_REF") != f"{github.repo}/.github/workflows/deploy.yml@refs/heads/main"
            or not isinstance(commit, str) or not deploy.SHA.fullmatch(commit)
            or production is None or type(identifier) is not int or identifier <= 0
            or production.get("sha") != commit or production.get("ref") != "main"
            or production.get("environment") != "production" or production.get("task") != "deploy"):
        raise ValueError("Current protected production deployment identity does not match the workflow run")
    status = github.latest_status(identifier)
    prefix = f"https://github.com/{github.repo}/actions/runs/{run_id}/job/"
    log_url = status.get("log_url") if status else None
    if (status is None or status.get("state") not in ACTIVE_STATUSES
            or status.get("environment") != "production" or not isinstance(log_url, str)
            or not log_url.startswith(prefix) or not deploy.POSITIVE_INTEGER.fullmatch(log_url[len(prefix):])):
        raise ValueError("Current protected production deployment belongs to a different workflow run")
    job_id = int(log_url[len(prefix):])
    job = github.api(f"actions/jobs/{job_id}")
    if (job.get("id") != job_id or job.get("run_id") != int(run_id) or job.get("run_attempt") != int(attempt)
            or job.get("name") != job_name or job.get("head_sha") != commit or job.get("head_branch") != "main"
            or job.get("status") != "in_progress" or job.get("workflow_name") != "Deploy production"):
        raise ValueError("Current protected production deployment belongs to a different workflow job or attempt")
    return identifier


def require_same_production(github, production_id, job_name):
    if protected_production_id(github, job_name) != production_id:
        raise ValueError("Protected production deployment changed during the operation")


def current_attempt(production_id):
    return production_id if os.environ.get("GITHUB_RUN_ID") else None


def require_manifest_identity(payload, manifest):
    previous_commit = None if manifest is None else json.loads(manifest)["commit"]
    if payload["commit"] != previous_commit or payload["manifest_sha256"] != deploy.digest(manifest):
        raise ValueError("Published manifest differs from the trusted previous release")


def require_previous_release(github, manifest, production_id, snapshot):
    record, status = snapshot
    if record is None:
        if manifest is not None:
            raise ValueError("Published manifest has no trusted release record")
        require_recorded_production(github, None, production_id, current_attempt(production_id))
        return
    if status is None or status["state"] != "success":
        raise ValueError("Previous release record is incomplete; recover or complete the operation")
    payload = trusted_payload(record)
    require_manifest_identity(payload, manifest)
    require_recorded_production(github, payload["production_deployment_id"], production_id, current_attempt(production_id))


def require_recovery_release(github, remote, backup, plan, production_id, snapshot):
    pending = deploy.require_transaction(remote, {None, deploy.transaction_marker(plan)})
    manifest = remote.read(deploy.MANIFEST)
    record, status = snapshot
    legacy_plan = plan.get("schema") != deploy.DELTA_SCHEMA
    if record is None:
        # A matching marker from a deployment predating trusted release records
        # still authenticates its full recovery plan.
        if pending is not None and legacy_plan:
            return manifest, pending
        if pending is not None or manifest is not None:
            raise ValueError("Recovery has no matching trusted release record")
        require_recorded_production(github, None, production_id, current_attempt(production_id))
        return manifest, pending
    payload = trusted_payload(record)
    require_recorded_production(github, payload["production_deployment_id"], production_id, current_attempt(production_id))
    if status is not None and status["state"] == "success":
        if pending is None:
            require_manifest_identity(payload, manifest)
        elif not (legacy_plan and payload["schema"] == 1 and payload["manifest_sha256"] in {
                plan["before"][deploy.MANIFEST], plan["after"][deploy.MANIFEST]}):
            raise ValueError("Pending transaction conflicts with the completed trusted release record")
        return manifest, pending
    # An interrupted publication or recovery created its record before changing
    # live content. Its exact backup must be used even if marker creation/removal
    # was interrupted and the marker is absent.
    if payload.get("state") not in {"before", "after"}:
        raise ValueError("Incomplete trusted release record has no recovery state")
    _, recorded_plan = matching_record_payload(record, backup, payload["state"], previous_operation=True)
    if recorded_plan != plan:
        raise ValueError("Recovery plan changed while authorizing recovery")
    if payload["schema"] == 1 and pending is None:
        github.require_archived_plan(plan)
    return manifest, pending


@contextmanager
def exclusive_release_operation(github, remote, job_name):
    manual = not os.environ.get("GITHUB_RUN_ID")
    if manual:
        github.require_idle()
    with remote.operation_lock():
        if manual:
            github.require_idle()
        yield protected_production_id(github, job_name)


def require_source_run(commit, run_id, attempt):
    if os.environ.get("GITHUB_RUN_ID") and (commit, run_id, attempt) != (
            os.environ.get("GITHUB_SHA"), os.environ["GITHUB_RUN_ID"], os.environ.get("GITHUB_RUN_ATTEMPT")):
        raise ValueError("Recovery backup does not match the current deployment run")


def prepare_release(github, remote, site, backup, commit, artifact_digest, run_id, run_attempt):
    require_source_run(commit, run_id, run_attempt)
    with remote.metrics.phase("preparation_backup"), exclusive_release_operation(github, remote, "deploy") as production_id:
        deploy.prepare(remote, site, backup, commit, artifact_digest, run_id, run_attempt,
                       verify_previous=lambda manifest: require_previous_release(
                           github, manifest, production_id, latest_release_snapshot(github)))


def run_release_operation(github, remote, backup, state, authorize, apply_release):
    job_name = "deploy" if state == "after" else "rollback"
    with exclusive_release_operation(github, remote, job_name) as production_id:
        with remote.metrics.phase("preparation_backup"):
            plan, contents = deploy.load_backup(backup)
            snapshot = latest_release_snapshot(github)
            manifest, pending = authorize(plan, contents, production_id, snapshot)
        record_id = None

        def begin(applied_plan):
            nonlocal record_id
            if applied_plan != plan:
                raise ValueError("Recovery plan changed during staging")
            if latest_release_snapshot(github) != snapshot:
                raise ValueError("Trusted release record changed during staging")
            if remote.read(deploy.MANIFEST) != manifest or remote.read(deploy.PENDING) != pending:
                raise ValueError("Production transaction state changed during staging")
            require_same_production(github, production_id, job_name)
            record_id = begin_record(github, backup, state, production_id, plan)
            print(f"Production release record: {record_id}", flush=True)
            require_same_production(github, production_id, job_name)
            require_record_for_completion(github, backup, state, record_id, plan)

        with remote.metrics.phase("staging_publish"):
            apply_release(begin)
        if record_id is None:
            raise ValueError("Missing production release record for completed file operation")
        with remote.metrics.phase("verification"):
            require_record_for_completion(github, backup, state, record_id, plan)
            verify_target_public(backup, state)
            require_same_production(github, production_id, job_name)
            require_record_for_completion(github, backup, state, record_id, plan)
        deploy.finish(remote, backup, state)
        with remote.metrics.phase("finalization"):
            require_same_production(github, production_id, job_name)
            complete_record(github, backup, state, record_id, plan)


def publish_release(github, remote, site, backup, commit, artifact_digest):
    def authorize(plan, contents, production_id, snapshot):
        require_source_run(commit, plan["run_id"], plan["run_attempt"])
        require_previous_release(github, contents[deploy.MANIFEST], production_id, snapshot)
        return contents[deploy.MANIFEST], None

    def apply_release(begin):
        deploy.publish(remote, site, backup, commit, artifact_digest, before_apply=begin)
    run_release_operation(github, remote, backup, "after", authorize, apply_release)


def restore_release(github, remote, backup):
    def authorize(plan, contents, production_id, snapshot):
        return require_recovery_release(github, remote, backup, plan, production_id, snapshot)

    def apply_release(begin):
        deploy.restore(remote, backup, before_apply=begin)
    run_release_operation(github, remote, backup, "before", authorize, apply_release)


def resume_release(github, remote, backup, state, record_id):
    job_name = "deploy" if state == "after" else "rollback"
    with exclusive_release_operation(github, remote, job_name) as production_id:
        with remote.metrics.phase("preparation_backup"):
            payload, plan = require_record_for_completion(github, backup, state, record_id)
            pending = deploy.require_transaction(remote, {None, deploy.transaction_marker(plan)})
            if payload["schema"] == 1 and pending is None:
                github.require_archived_plan(plan)
        with remote.metrics.phase("verification"):
            verify_target_public(backup, state)
            require_same_production(github, production_id, job_name)
            require_record_for_completion(github, backup, state, record_id, plan)
        deploy.finish(remote, backup, state)
        with remote.metrics.phase("finalization"):
            require_same_production(github, production_id, job_name)
            complete_record(github, backup, state, record_id, plan)


@dataclass(frozen=True)
class Release:
    record_id: int
    status_id: int
    production_id: int | None
    commit: str
    manifest_sha256: str


def active_release(github):
    github.require_idle()
    production = github.latest_deployment("production")
    production_id = deployment_id(production)
    record = github.latest_deployment(RECORD_ENVIRONMENT)
    if record is None:
        # A historical baseline record can never supersede a normal release
        # operation, even if it is registered while a publication starts.
        record = github.latest_deployment(BASELINE_ENVIRONMENT)
        if record is None:
            raise Inconclusive("The initial production release has no registered manifest record")

    status = github.latest_status(record["id"])
    if status is None or status["state"] != "success":
        raise Inconclusive(f"Production release record {record['id']} is incomplete; recover or complete the operation")
    try:
        payload = trusted_payload(record)
    except ValueError as error:
        raise Inconclusive(str(error)) from error
    require_recorded_production(github, payload["production_deployment_id"], production_id)
    commit, checksum = payload.get("commit"), payload.get("manifest_sha256")
    if commit is None and checksum is None:
        raise Inconclusive("Recovery restored a state before the first managed release")
    return Release(record["id"], status["id"], production_id, commit, checksum)


def verified_baseline(github):
    """Resolve the known historical deployment, only for one-time registration."""
    github.require_idle()
    if github.latest_deployment(RECORD_ENVIRONMENT) is not None:
        raise Inconclusive("A newer production release record already exists")
    production = github.latest_deployment("production")
    production_id = deployment_id(production)
    require_recorded_production(github, BASELINE_DEPLOYMENT, production_id)
    baseline = (production if production_id == BASELINE_DEPLOYMENT
                else github.api(f"deployments/{BASELINE_DEPLOYMENT}"))
    if baseline["sha"] != BASELINE_COMMIT:
        raise Inconclusive("The initial deployment source commit differs from the verified baseline")
    status = github.latest_status(BASELINE_DEPLOYMENT)
    if status is None or status["id"] != BASELINE_STATUS or status["state"] != "success":
        raise Inconclusive("The initial production deployment is no longer the verified baseline")
    return Release(BASELINE_DEPLOYMENT, status["id"], production_id, BASELINE_COMMIT, BASELINE_DIGEST)


def manifest_files(data, release):
    actual = deploy.digest(data)
    if actual != release.manifest_sha256:
        raise ValueError(f"Manifest SHA-256 mismatch: expected {release.manifest_sha256}, observed {actual}")
    manifest = json.loads(data, object_pairs_hook=deploy.unique_object)
    if not isinstance(manifest, dict) or manifest.keys() != {"commit", "files"}:
        raise ValueError("Invalid manifest structure")
    if manifest["commit"] != release.commit:
        raise ValueError(f"Manifest source commit mismatch: expected {release.commit}, observed {manifest['commit']!r}")
    files = manifest["files"]
    # The manifest digest authenticates the complete inventory. Do not bind it
    # to the current build's required paths, which can differ after a rollback.
    if not isinstance(files, dict) or not files:
        raise ValueError("Manifest has no managed files")
    for path, checksum in files.items():
        # Paths must be relative, strictly canonical and confined to the same
        # HTTPS origin. Accept future managed asset types without an extension filter.
        if not all(PATH_PART.fullmatch(part) for part in path.split("/")):
            raise ValueError(f"Unsafe public manifest path: {path!r}")
        if not isinstance(checksum, str) or not deploy.DIGEST.fullmatch(checksum):
            raise ValueError(f"Invalid SHA-256 for {path!r}")
    return files


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Response:
    status: int | None
    checksum: str | None = None
    size: int = 0
    body: bytes | None = None
    error: str | None = None


def fetch_public(path, *, include_body=False):
    url = f"https://{deploy.HOST}/{quote(path, safe='/')}?{urlencode({'integrity': uuid4().hex})}"
    request = Request(url, headers={"Cache-Control": "no-cache, no-store", "Pragma": "no-cache",
                                    "Accept-Encoding": "identity"})
    size = 0
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            checksum = sha256()
            body = bytearray() if include_body else None
            while chunk := response.read(64 * 1024):
                size += len(chunk)
                checksum.update(chunk)
                if body is not None:
                    body.extend(chunk)
            length = response.headers.get("Content-Length")
            if length is not None and length != str(size):
                return Response(None, size=size, error=f"Incomplete HTTP response: expected {length} bytes, read {size}")
            return Response(response.status, checksum.hexdigest(), size,
                            bytes(body) if body is not None else None)
    except HTTPError as error:
        error.close()
        return Response(error.code)
    except (OSError, HTTPException, URLError) as error:
        return Response(None, size=size, error=str(error))


def http_problem(response):
    return response.error or f"HTTP {response.status}"


def operation_problems(fetch):
    problems = []
    for path in (deploy.PENDING, deploy.OPERATION_LOCK):
        response = fetch(path)
        if response.status == 200:
            # A host-wide soft 404 can return HTTP 200 for nonexistent paths.
            # Distinguish that response from an actual transaction/lock file.
            probe = fetch(f".world-illustrated-integrity-probe-{uuid4().hex}")
            if probe.status == 200 and probe.checksum == response.checksum:
                problems.append(f"{path}: HTTP 200 returned the same content as a nonexistent path")
                continue
            raise Inconclusive(f"Production operation or transaction marker is present: {path}")
        if response.status != 404:
            problems.append(f"{path}: {http_problem(response)}")
    return problems


def check_file(item, fetch):
    path, expected = item
    response = fetch(path)
    if response.status != 200:
        return response.size, f"{path}: {http_problem(response)}"
    if response.checksum != expected:
        return response.size, f"{path}: expected SHA-256 {expected}, observed {response.checksum}"
    return response.size, None


def checked_manifest(response, release):
    if response.status != 200:
        raise ValueError(http_problem(response))
    return manifest_files(response.body, release)


def fetch_release(path, *, include_body=False):
    # Preserve the deployment smoke check's retries on transient HTTP failures.
    for delay in (1, 2, 4, None):
        response = fetch_public(path, include_body=include_body)
        if delay is None or response.status not in {None, 408, 429, 500, 502, 503, 504}:
            return response
        time.sleep(delay)


def verify_target_public(backup, state, fetch=None):
    if fetch is None:
        fetch = fetch_release
    plan, commit, checksum = target_release(backup, state)
    expected = plan[state]
    target = Release(0, 0, None, commit, checksum) if commit is not None else None

    def verify_manifest():
        response = fetch(deploy.MANIFEST, include_body=True)
        if target is None:
            if response.status != 404:
                raise ValueError(f"Expected no public release manifest: {http_problem(response)}")
        else:
            checked_manifest(response, target)

    verify_manifest()
    # Always check the canonical root and both catalog pages when present,
    # including catalogs whose content did not change in the release.
    for path in ("index.html", "en/index.html", "ru/index.html"):
        if expected.get(path) is not None:
            route = path.removesuffix("index.html")
            _, problem = check_file((route, expected[path]), fetch)
            if problem:
                raise ValueError(f"Canonical page /{problem}")

    def check_path(path):
        if expected[path] is None:
            response = fetch(path)
            if response.status != 404:
                return f"{path}: expected HTTP 404, observed {http_problem(response)}"
            return None
        _, problem = check_file((path, expected[path]), fetch)
        return problem

    paths = deploy.affected_paths(plan) - {deploy.MANIFEST}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for problem in pool.map(check_path, sorted(paths)):
            if problem:
                raise ValueError(problem)
    verify_manifest()


@dataclass
class Audit:
    release: Release | None = None
    files: int = 0
    downloaded: int = 0
    mismatches: tuple = ()
    inconclusive: str | None = None


def read_release(github, release_reader):
    try:
        return release_reader(github)
    except (subprocess.SubprocessError, OSError, KeyError, ValueError, TypeError) as error:
        raise Inconclusive(f"Could not establish production verification state: {error}") from error


def audit(github, workers=8, fetch=fetch_public, release_reader=active_release):
    result = Audit()
    try:
        result.release = read_release(github, release_reader)
        mismatches = operation_problems(fetch)
        first = fetch(deploy.MANIFEST, include_body=True)
        result.downloaded += first.size
        try:
            files = checked_manifest(first, result.release)
        except (ValueError, UnicodeError) as error:
            mismatches.append(f"{deploy.MANIFEST}: {error}")
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for size, problem in pool.map(lambda item: check_file(item, fetch), sorted(files.items())):
                    result.files += 1
                    result.downloaded += size
                    if problem:
                        mismatches.append(problem)
        # A concurrent operation may replace the manifest even if it restores
        # the same commit later. The record ID detects that ABA change too.
        last = fetch(deploy.MANIFEST, include_body=True)
        result.downloaded += last.size
        mismatches.extend(operation_problems(fetch))
        if read_release(github, release_reader) != result.release:
            raise Inconclusive("The trusted release record changed during verification")
        if first.status == last.status == 200 and first.checksum != last.checksum:
            raise Inconclusive("The public manifest changed during verification")
        # A failed HTTP request is not evidence that the release changed. Keep
        # verified file discrepancies and report the failed final manifest check.
        try:
            checked_manifest(last, result.release)
        except (ValueError, UnicodeError) as error:
            mismatches.append(f"{deploy.MANIFEST}: {error}")
        result.mismatches = tuple(dict.fromkeys(mismatches))
    except Inconclusive as error:
        result.inconclusive = str(error)
    return result


def report(result, elapsed):
    if result.inconclusive:
        outcome = "INCONCLUSIVE"
    elif result.mismatches:
        outcome = "FAILED"
    else:
        outcome = "VERIFIED"
    lines = [f"Production integrity: {outcome}"]
    if result.release:
        lines.extend([f"Source commit: {result.release.commit}",
                      f"Release record: {result.release.record_id}",
                      f"Expected manifest SHA-256: {result.release.manifest_sha256}"])
    lines.extend([f"Managed files checked: {result.files}",
                  f"Downloaded: {result.downloaded} bytes (including manifest checks)",
                  f"Elapsed: {elapsed:.1f} s"])
    if result.inconclusive:
        lines.append(result.inconclusive)
    else:
        lines.append(f"Mismatches: {len(result.mismatches)}")
        lines.extend(result.mismatches)
    message = "\n".join(lines) + "\n"
    print(message, end="")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as output:
            output.write(f"## {lines[0]}\n\n```text\n" + "\n".join(lines[1:]) + "\n```\n")
    return 2 if result.inconclusive else int(bool(result.mismatches))


def register_baseline(github, backup, fetch=fetch_public):
    plan, commit, checksum = target_release(backup, "after")
    if (plan["run_id"], plan["run_attempt"], commit, checksum) != (
            BASELINE_RUN, BASELINE_ATTEMPT, BASELINE_COMMIT, BASELINE_DIGEST):
        raise ValueError("Recovery plan does not match the independently verified initial release")
    started = time.monotonic()
    result = audit(github, fetch=fetch, release_reader=verified_baseline)
    if report(result, time.monotonic() - started):
        raise ValueError("The initial release must pass the full audit before registration")
    payload = {
        "schema": 1, "commit": commit, "manifest_sha256": checksum, "state": "after",
        "backup_run_id": BASELINE_RUN, "backup_run_attempt": BASELINE_ATTEMPT,
        "operation_run_id": BASELINE_RUN, "operation_run_attempt": BASELINE_ATTEMPT,
        "production_deployment_id": BASELINE_DEPLOYMENT,
    }
    record = github.latest_deployment(BASELINE_ENVIRONMENT)
    if record is None:
        record = create_record(github, BASELINE_ENVIRONMENT, payload, commit)
    if (record["task"] != RECORD_TASK or record["sha"] != commit
            or deployment_payload(record) != payload):
        raise ValueError("The existing historical baseline record has a different identity")
    status = github.latest_status(record["id"])
    if status is None or status["state"] != "success":
        mark_record_verified(github, BASELINE_ENVIRONMENT, record["id"], payload)
    print(f"Registered verified baseline deployment: {record['id']}")
    return record["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), required=not os.environ.get("GITHUB_REPOSITORY"))
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("audit")
    verify.add_argument("--workers", type=int, choices=range(1, 17), default=8)
    baseline = commands.add_parser("register-baseline")
    baseline.add_argument("--backup", type=Path, required=True)
    args = parser.parse_args()
    github = GitHub(args.repo)
    if args.command == "register-baseline":
        register_baseline(github, args.backup)
    else:
        started = time.monotonic()
        return report(audit(github, args.workers), time.monotonic() - started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
