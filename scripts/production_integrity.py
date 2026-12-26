"""Record verified production releases and audit the public site over HTTPS."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import time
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
                raise Inconclusive("The trusted release's production deployment is missing")
            page += 1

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
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError("Invalid production deployment payload")
    return payload


def require_recorded_production(github, anchor, latest):
    if anchor == latest:
        return
    # A rejected or failed job that never reached begin() has no release
    # record. It cannot replace the last verified release. A pending marker
    # or a newer release record is checked independently by the auditor.
    if anchor is None or latest is None:
        raise Inconclusive("The latest production deployment has no matching trusted release record")
    for attempt in github.previous_production_attempts(anchor, latest):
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


def record_payload(backup, state, production_id):
    plan, commit, checksum = target_release(backup, state)
    return {
        "schema": 1,
        "commit": commit,
        "manifest_sha256": checksum,
        "state": state,
        "backup_run_id": plan["run_id"],
        "backup_run_attempt": plan["run_attempt"],
        "operation_run_id": os.environ.get("GITHUB_RUN_ID"),
        "operation_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "production_deployment_id": production_id,
    }, plan["commit"]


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


def begin_record(github, backup, state):
    payload, source_commit = record_payload(backup, state, deployment_id(github.latest_deployment("production")))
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


def require_record_for_completion(github, backup, state, record_id):
    record = github.latest_deployment(RECORD_ENVIRONMENT)
    if deployment_id(record) != record_id or record["task"] != RECORD_TASK:
        raise ValueError("Production operation no longer matches the latest release record")
    recorded = deployment_payload(record)
    # Preserve the deployment associated with the original operation. A later
    # failed attempt that never created a new record cannot supersede it.
    anchor = recorded["production_deployment_id"]
    require_recorded_production(github, anchor, deployment_id(github.latest_deployment("production")))
    payload, source_commit = record_payload(backup, state, anchor)
    if payload["operation_run_id"] is None:
        # An authorized manual recovery can complete the original workflow's
        # record after repeating the verification steps while production is idle.
        payload["operation_run_id"] = recorded.get("operation_run_id")
        payload["operation_run_attempt"] = recorded.get("operation_run_attempt")
    if recorded != payload or record["sha"] != (payload["commit"] or source_commit):
        raise ValueError("Production operation no longer matches the latest release record")
    return payload


def complete_record(github, backup, state, record_id):
    payload = require_record_for_completion(github, backup, state, record_id)
    status = github.latest_status(record_id)
    if status is None or status["state"] != "success":
        mark_record_verified(github, RECORD_ENVIRONMENT, record_id, payload)


def run_release_operation(github, remote, backup, state, apply_release, smoke_site):
    manual = not os.environ.get("GITHUB_RUN_ID")
    if manual:
        github.require_idle()
    with remote.operation_lock():
        if manual:
            github.require_idle()
        record_id = None

        def begin():
            nonlocal record_id
            record_id = begin_record(github, backup, state)
            print(f"Production release record: {record_id}", flush=True)

        apply_release(begin)
        if record_id is None:
            raise ValueError("Missing production release record for completed file operation")
        deploy.smoke(smoke_site, uuid4().hex, allow_missing=state == "before")
        deploy.finish(remote, backup, state)
        complete_record(github, backup, state, record_id)


def publish_release(github, remote, site, backup, commit, artifact_digest):
    def apply_release(begin):
        deploy.publish(remote, site, backup, commit, artifact_digest, before_apply=begin)
    run_release_operation(github, remote, backup, "after", apply_release, site)


def restore_release(github, remote, backup):
    def apply_release(begin):
        deploy.restore(remote, backup, before_apply=begin)
    run_release_operation(github, remote, backup, "before", apply_release, backup / "files")


def resume_release(github, remote, backup, state, record_id):
    manual = not os.environ.get("GITHUB_RUN_ID")
    if manual:
        github.require_idle()
    with remote.operation_lock():
        if manual:
            github.require_idle()
        require_record_for_completion(github, backup, state, record_id)
        verify_target_public(backup, state)
        deploy.finish(remote, backup, state)
        complete_record(github, backup, state, record_id)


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
    payload = deployment_payload(record)
    if (record["task"] != RECORD_TASK or payload.get("schema") != 1
            or "production_deployment_id" not in payload):
        raise Inconclusive("The latest production deployment has no matching trusted release record")
    require_recorded_production(github, payload["production_deployment_id"], production_id)
    commit, checksum = payload.get("commit"), payload.get("manifest_sha256")
    if commit is None and checksum is None:
        raise Inconclusive("Recovery restored a state before the first managed release")
    if (not isinstance(commit, str) or not deploy.SHA.fullmatch(commit) or record["sha"] != commit
            or not isinstance(checksum, str) or not deploy.DIGEST.fullmatch(checksum)):
        raise Inconclusive("Invalid trusted production release identity")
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


def unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"Duplicate manifest key: {key!r}")
        result[key] = value
    return result


def manifest_files(data, release):
    actual = deploy.digest(data)
    if actual != release.manifest_sha256:
        raise ValueError(f"Manifest SHA-256 mismatch: expected {release.manifest_sha256}, observed {actual}")
    manifest = json.loads(data, object_pairs_hook=unique_object)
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


def verify_target_public(backup, state, fetch=fetch_public):
    _, commit, checksum = target_release(backup, state)
    if commit is None:
        deploy.smoke(backup / "files", uuid4().hex, allow_missing=True)
        response = fetch(deploy.MANIFEST)
        if response.status != 404:
            raise ValueError(f"Expected no public release manifest: {http_problem(response)}")
        return
    target = Release(0, 0, None, commit, checksum)
    files = checked_manifest(fetch(deploy.MANIFEST, include_body=True), target)
    for path in ("index.html", "en/index.html", "ru/index.html"):
        if path in files:
            route = path.removesuffix("index.html")
            _, problem = check_file((route, files[path]), fetch)
            if problem:
                raise ValueError(f"Canonical page /{problem}")
    with ThreadPoolExecutor(max_workers=8) as pool:
        for _, problem in pool.map(lambda item: check_file(item, fetch), sorted(files.items())):
            if problem:
                raise ValueError(problem)
    checked_manifest(fetch(deploy.MANIFEST, include_body=True), target)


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
