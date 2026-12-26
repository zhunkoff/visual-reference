"""Stage and publish a validated site over SFTP, with a reversible backup."""

import argparse
from collections import Counter
from contextlib import contextmanager
import errno
from hashlib import sha256
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile
import time
from urllib.parse import urlencode
import uuid


HOST = "world-illustrated.com"
DOCUMENT_ROOT = "domains/world-illustrated.com/public_html"
MANIFEST = ".world-illustrated-release.json"
PENDING = ".world-illustrated-pending.json"
OPERATION_LOCK = ".world-illustrated-operation.json"
KNOWN_HOSTS = Path(__file__).resolve().parents[1] / ".github" / "production_known_hosts"
FIXED_FILES = {
    "index.html", "robots.txt", "sitemap.xml", "assets/site.css",
    "en/index.html", "ru/index.html", "en/catalog.png", "ru/catalog.png",
}
GUIDE_FILE = re.compile(
    r"(en|ru)/([a-z0-9]+(?:-[a-z0-9]+)*)/(?:index\.html|\2\.\1\.(?:pdf|svg|png))"
)
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
POSITIVE_INTEGER = re.compile(r"[1-9][0-9]*")
# Only static asset types, with optional content-hash/minification suffixes.
# Apache can associate handlers with intermediate extensions as well.
ASSET_DIRECTORY = re.compile(r"assets(?:/[A-Za-z0-9][A-Za-z0-9_-]*)*")
ASSET_FILE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.(?:min|bundle|chunk|module|worker|css|m?js|[0-9a-f]{6,64}))*"
    r"\.(?:css|js|mjs|map|json|png|jpe?g|gif|webp|avif|ico|svg|woff2?|ttf|otf|wasm|txt|xml)", re.IGNORECASE,
)
DELTA_SCHEMA = 2


def static_asset(path):
    parent, separator, name = path.rpartition("/")
    return separator and ASSET_DIRECTORY.fullmatch(parent) and ASSET_FILE.fullmatch(name)


def site_path(path):
    if (not isinstance(path, str) or (path not in FIXED_FILES
            and not GUIDE_FILE.fullmatch(path) and not static_asset(path))):
        raise ValueError(f"Unexpected site path: {path!r}")
    return path


def managed_path(path):
    return path if path == MANIFEST else site_path(path)


def parent_directories(paths):
    return {str(parent) for path in paths for parent in PurePosixPath(path).parents
            if parent != PurePosixPath(".")}


def digest(data):
    return None if data is None else sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def regular_files(directory):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError(f"Expected a real directory: {directory}")
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink: {path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError(f"Not a regular file: {path}")
        yield path.relative_to(directory).as_posix(), path


def file_map(directory):
    files = {site_path(name): path.read_bytes() for name, path in regular_files(directory)}
    if not FIXED_FILES <= files.keys():
        raise ValueError("The site artifact is missing required files")
    return files


def release_manifest(checksums, commit):
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise ValueError("Expected a full source commit SHA")
    if not isinstance(checksums, dict) or not FIXED_FILES <= checksums.keys():
        raise ValueError("Invalid deployed release manifest")
    for path, checksum in checksums.items():
        site_path(path)
        if not isinstance(checksum, str) or not DIGEST.fullmatch(checksum):
            raise ValueError("Invalid deployed file checksum")
    if checksums.keys() & parent_directories(checksums):
        raise ValueError("File conflicts with a managed directory")
    return json_bytes({"commit": commit, "files": checksums})


def release(files, commit):
    return release_manifest({path: digest(data) for path, data in files.items()}, commit)


def verified_artifact(site, commit, expected_digest):
    files = file_map(site)
    manifest = release(files, commit)
    if digest(manifest) != expected_digest:
        raise ValueError("Site artifact differs from the validated build digest")
    return files, manifest


def previous_files(data):
    if data is None:
        return {}
    manifest = json.loads(data, object_pairs_hook=unique_object)
    if not isinstance(manifest, dict) or manifest.keys() != {"commit", "files"}:
        raise ValueError("Invalid deployed release manifest")
    release_manifest(manifest["files"], manifest["commit"])
    return manifest["files"]


def unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def classify_paths(before, after):
    groups = {name: [] for name in ("added", "changed", "removed", "unchanged")}
    for path in sorted(before.keys() | after.keys()):
        if path == MANIFEST:
            continue
        old, new = before.get(path), after.get(path)
        if old is None:
            groups["added"].append(path)
        elif new is None:
            groups["removed"].append(path)
        elif old != new:
            groups["changed"].append(path)
        else:
            groups["unchanged"].append(path)
    return groups


def affected_paths(plan):
    if plan.get("schema") != DELTA_SCHEMA:
        return set(plan["before"])
    return {path for path in plan["before"]
            if path == MANIFEST or plan["before"][MANIFEST] is None
            or plan["before"][path] != plan["after"][path]}


def classified_release(plan):
    # The first publication can replace an unmanaged placeholder. Classify it
    # as added to the managed release, while still backing up its original bytes.
    before = plan["before"] if plan["before"][MANIFEST] is not None else {}
    return classify_paths(before, plan["after"])


def plan_digest(plan):
    return digest(json_bytes(plan))


def transaction_marker(plan):
    return json_bytes({
        "commit": plan["commit"], "run_id": plan["run_id"],
        "run_attempt": plan["run_attempt"], "plan_sha256": plan_digest(plan),
    })


def require_transaction(remote, allowed):
    pending = remote.read(PENDING)
    if pending not in allowed:
        detail = "missing marker" if pending is None else "unrecognized marker"
        if pending is not None:
            try:
                value = json.loads(pending)
                validate_run(value["run_id"], value["run_attempt"])
                detail = f"run {value['run_id']} attempt {value['run_attempt']}"
            except (ValueError, KeyError, TypeError):
                pass
        raise ValueError(f"Production transaction does not match. Restore the unfinished backup first: {detail}")
    return pending


class DeploymentMetrics:
    def __init__(self):
        self.started = time.monotonic()
        self.phases = Counter({name: 0.0 for name in ("preparation_backup", "staging_publish",
                                                     "verification", "finalization")})
        self.operations = Counter()
        self.transfers = Counter({f"{kind}_{direction}": 0 for kind in ("content", "control")
                                  for direction in ("uploaded", "downloaded")})
        self.classification = {}

    @contextmanager
    def phase(self, name):
        started = time.monotonic()
        previous = sum(self.phases.values())
        try:
            yield
        finally:
            # Nested verification/finalization phases must not be counted twice.
            self.phases[name] += time.monotonic() - started - (sum(self.phases.values()) - previous)

    def plan(self, plan, state="after"):
        self.classification = {name: len(paths) for name, paths in classified_release(plan).items()}
        if state == "before":
            self.classification["added"], self.classification["removed"] = (
                self.classification["removed"], self.classification["added"])

    def snapshot(self, command):
        return {
            "command": command,
            "phase_seconds": dict(self.phases),
            "started_monotonic": self.started,
            "active_seconds": time.monotonic() - self.started,
            "sftp_operations": dict(self.operations),
            "sftp_bytes": dict(self.transfers),
            "files": self.classification,
        }

    def start_recovery(self, metrics_file):
        metrics_file.write_bytes(json_bytes([self.snapshot("recovery_preparation")]))

    def previous_steps(self, command, metrics_file):
        previous_command = {"publish": "prepare", "restore": "recovery_preparation"}.get(command)
        if metrics_file is None or not previous_command or not metrics_file.exists():
            return []
        previous = json.loads(metrics_file.read_text())
        if len(previous) != 1 or previous[0]["command"] != previous_command:
            raise ValueError("Production metrics do not belong to this operation")
        return previous

    def report(self, command, metrics_file=None, previous=None):
        current = self.snapshot(command)
        if previous is None:
            previous = self.previous_steps(command, metrics_file)
        steps = [*previous, current]
        if metrics_file is not None:
            metrics_file.write_bytes(json_bytes(steps))
        phases, operations, transfers = Counter(), Counter(), Counter()
        for step in steps:
            phases.update(step["phase_seconds"])
            operations.update(step["sftp_operations"])
            transfers.update(step["sftp_bytes"])
        script_seconds = sum(step["active_seconds"] for step in steps)
        elapsed = current["started_monotonic"] + current["active_seconds"] - steps[0]["started_monotonic"]
        handoff = max(0, elapsed - script_seconds)
        if command == "restore":
            phases["preparation_backup"] += handoff
        summary = {
            "commands": [step["command"] for step in steps],
            "files": self.classification or steps[0]["files"],
            "phase_seconds": {name: round(seconds, 3) for name, seconds in phases.items()},
            "total_active_seconds": round(elapsed, 3),
            "script_seconds": round(script_seconds, 3),
            "artifact_handoff_seconds": round(handoff if command == "publish" else 0, 3),
            "recovery_preparation_seconds": round(handoff if command == "restore" else 0, 3),
            "sftp_operations": dict(operations),
            "sftp_operation_count": sum(operations.values()),
            "sftp_bytes": dict(transfers),
        }
        print(f"Production operation summary: {json.dumps(summary, sort_keys=True)}", flush=True)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
                output.write(f"\n### Production {command}\n\n```json\n{json.dumps(summary, indent=2)}\n```\n")


class RemoteSite:
    def __init__(self, sftp, metrics=None):
        self.sftp = sftp
        self.metrics = metrics if metrics is not None else DeploymentMetrics()
        self.content_staging = set()
        home = PurePosixPath(self.call("normalize", sftp.normalize, "."))
        if not home.is_absolute():
            raise ValueError("SFTP home is not an absolute path")
        self.root = home / DOCUMENT_ROOT
        self.require_directory(self.root)

    def call(self, operation, method, *args, **kwargs):
        self.metrics.operations[operation] += 1
        return method(*args, **kwargs)

    @contextmanager
    def open(self, path, mode):
        with self.call("open", self.sftp.open, str(path), mode) as handle:
            try:
                yield handle
            finally:
                self.metrics.operations["close"] += 1

    def transfer(self, path, direction, size):
        relative = path.relative_to(self.root)
        name = relative.parts[0]
        control = name in {MANIFEST, PENDING, OPERATION_LOCK} or name.startswith(".world-illustrated-stage-")
        content = path in self.content_staging or not control
        self.metrics.transfers[f"{'content' if content else 'control'}_{direction}"] += size

    def attrs(self, path):
        try:
            return self.call("lstat", self.sftp.lstat, str(path))
        except OSError as error:
            if error.errno == errno.ENOENT:
                return None
            raise

    def require_directory(self, path):
        # REALPATH follows every ancestor; reject any substituted parent as well
        # as a symlink at the final component. Repeat before each operation.
        attrs = self.attrs(path)
        if (attrs is None or not stat.S_ISDIR(attrs.st_mode)
                or self.call("normalize", self.sftp.normalize, str(path)) != str(path)):
            raise ValueError(f"Expected a real SFTP directory: {path}")

    def require_parent(self, path):
        if path == self.root or not path.is_relative_to(self.root):
            raise ValueError(f"SFTP path outside the document root: {path}")
        self.require_directory(path.parent)

    def regular_file(self, path):
        self.require_parent(path)
        attrs = self.attrs(path)
        if attrs is not None and not stat.S_ISREG(attrs.st_mode):
            raise ValueError(f"Expected a regular SFTP file: {path}")
        return attrs

    def mkdir(self, path, mode):
        self.require_parent(path)
        self.call("mkdir", self.sftp.mkdir, str(path), mode=mode)
        self.require_directory(path)

    def directory(self, path, create=False):
        if path != "." and not ASSET_DIRECTORY.fullmatch(path):
            site_path(f"{path}/index.html")
        self.require_directory(self.root)
        parent = self.root
        for part in PurePosixPath(path).parts:
            parent /= part
            if self.attrs(parent) is None:
                if not create:
                    return None
                self.mkdir(parent, mode=0o755)
            self.require_directory(parent)
        return parent

    def destination(self, path, create=False):
        relative = PurePosixPath(path if path in {PENDING, OPERATION_LOCK} else managed_path(path))
        parent = self.directory(str(relative.parent), create)
        return None if parent is None else parent / relative.name

    def directory_present(self, path):
        return self.directory(path) is not None

    def directory_entries(self, path):
        self.require_directory(path)
        entries = self.call("listdir", self.sftp.listdir, str(path))
        self.require_directory(path)
        return entries

    def read_file(self, path):
        if self.regular_file(path) is None:
            return None
        self.require_parent(path)
        with self.open(path, "rb") as handle:
            data = self.call("read", handle.read)
            self.transfer(path, "downloaded", len(data))
        if self.regular_file(path) is None:
            raise ValueError(f"SFTP file disappeared while reading: {path}")
        return data

    def read(self, path):
        destination = self.destination(path)
        return None if destination is None else self.read_file(destination)

    def stage_file(self, path, data):
        self.require_parent(path)
        with self.open(path, "xb+") as handle:
            self.call("write", handle.write, data)
            self.transfer(path, "uploaded", len(data))
            self.call("chmod", handle.chmod, 0o644)
        if digest(self.read_file(path)) != digest(data):
            raise ValueError(f"Staged file verification failed: {path}")

    def rename(self, source, destination, overwrite=True):
        if self.regular_file(source) is None:
            raise ValueError(f"Missing staged source: {source}")
        self.regular_file(destination)
        self.require_parent(source)
        self.require_parent(destination)
        if overwrite:
            self.call("posix_rename", self.sftp.posix_rename, str(source), str(destination))
        else:
            self.call("rename", self.sftp.rename, str(source), str(destination))

    def remove_file(self, path):
        if self.regular_file(path) is not None:
            self.require_parent(path)
            self.call("remove", self.sftp.remove, str(path))

    @contextmanager
    def operation_lock(self):
        # Exclusive SFTP creation is atomic. Keep this lock through release
        # recording, all live changes and verification, including manual recovery.
        path = self.root / OPERATION_LOCK
        owner = json_bytes({"id": uuid.uuid4().hex,
                            "run_id": os.environ.get("GITHUB_RUN_ID"),
                            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT")})
        print(f"Acquiring production operation lock {OPERATION_LOCK}: {owner.decode().strip()}", flush=True)
        self.regular_file(path)
        # An interrupted acquisition can leave a stale lock. Never remove a lock
        # whose creation or ownership is uncertain, even after losing the connection.
        self.stage_file(path, owner)
        try:
            yield
        finally:
            if self.read_file(path) != owner:
                raise ValueError("Production operation lock no longer belongs to this process")
            self.remove_file(path)

    def verify_directories(self, expected):
        for path, states in expected.items():
            if self.directory_present(path) not in states:
                raise ValueError(f"Remote directory differs from the expected state: {path}")

    def verify_expected(self, expected, expected_directories):
        for path, checksums in expected.items():
            if digest(self.read(path)) not in checksums:
                raise ValueError(f"Remote file changed during staging: {path}")
        self.verify_directories(expected_directories)

    def remove_created_directories(self, previous_directories):
        # Children first. Only directories absent before publication are eligible,
        # and rmdir can never remove a directory containing unrelated files.
        created = sorted((path for path, existed in previous_directories.items() if not existed),
                         key=lambda path: (path.count("/"), path), reverse=True)
        for path in created:
            directory = self.directory(path)
            if directory is not None and not self.directory_entries(directory):
                self.require_parent(directory)
                self.require_directory(directory)
                self.call("rmdir", self.sftp.rmdir, str(directory))

    def verify_restored_directories(self, previous_directories):
        for path, existed in previous_directories.items():
            directory = self.directory(path)
            if existed and directory is None:
                raise ValueError(f"Previously existing directory disappeared: {path}")
            if not existed and directory is not None and not self.directory_entries(directory):
                raise ValueError(f"Empty directory remains after recovery: {path}")

    def apply(self, files, expected, marker, allowed_pending, expected_directories, before_apply=None):
        # All new contents are uploaded and verified before changing any live file.
        stage = self.root / f".world-illustrated-stage-{uuid.uuid4().hex}"
        print(f"Staging files in {stage.name}", flush=True)
        self.mkdir(stage, mode=0o700)
        staged = {}
        temporary = []
        try:
            for path, data in files.items():
                managed_path(path)
                if data is None:
                    continue
                target = stage / str(len(temporary))
                temporary.append(target)
                if path != MANIFEST:
                    self.content_staging.add(target)
                self.stage_file(target, data)
                staged[path] = target

            # Test the server's atomic overwrite extension entirely inside staging.
            probe, replacement = stage / "probe", stage / "replacement"
            temporary.extend([probe, replacement])
            self.stage_file(probe, b"")
            self.stage_file(replacement, b"")
            self.rename(probe, replacement)

            # A durable, atomic marker prevents a subsequent deployment from
            # losing track of partially installed files, including new paths.
            marker_file = stage / "pending"
            temporary.append(marker_file)
            self.stage_file(marker_file, marker)
            # A conflict already present at the end of staging must stop the
            # operation before it records a new transaction or changes live files.
            self.verify_expected(expected, expected_directories)
            if before_apply is not None:
                require_transaction(self, allowed_pending)
                before_apply()
            if require_transaction(self, allowed_pending) is None:
                self.rename(marker_file, self.root / PENDING, overwrite=False)
            require_transaction(self, {marker})

            # Assets first, catalogs and root later, release manifest last.
            order = sorted(files, key=lambda path: (
                path == MANIFEST, files[path] is None, path == "index.html",
                path in {"en/index.html", "ru/index.html"}, path.endswith(".html"), path,
            ))
            for path in order:
                data = files[path]
                current = self.read(path)
                if digest(current) not in expected[path]:
                    raise ValueError(f"Remote file changed during staging: {path}")
                if current == data:
                    continue
                destination = self.destination(path, create=data is not None)
                if data is None:
                    self.remove_file(destination)
                else:
                    self.rename(staged[path], destination)
            with self.metrics.phase("verification"):
                self.verify({path: digest(data) for path, data in files.items()})
        finally:
            # Never follow a changed ancestor, even when cleaning up a failure.
            for path in temporary:
                self.remove_file(path)
                self.content_staging.discard(path)
            self.require_directory(stage)
            self.require_parent(stage)
            self.call("rmdir", self.sftp.rmdir, str(stage))

    def verify(self, checksums):
        for path, checksum in checksums.items():
            if digest(self.read(path)) != checksum:
                raise ValueError(f"Published file verification failed: {path}")


@contextmanager
def connect(metrics=None):
    import paramiko

    key = paramiko.Ed25519Key.from_private_key(io.StringIO(os.environ["SFTP_PRIVATE_KEY"]))
    with paramiko.SSHClient() as client:
        client.load_host_keys(str(KNOWN_HOSTS))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        client.connect(HOST, port=22, username=os.environ["SFTP_USERNAME"], pkey=key,
                       allow_agent=False, look_for_keys=False, timeout=30,
                       banner_timeout=30, auth_timeout=30)
        client.get_transport().set_keepalive(15)
        with client.open_sftp() as sftp:
            sftp.get_channel().settimeout(60)
            yield RemoteSite(sftp, metrics)


def validate_run(run_id, run_attempt):
    if any(not isinstance(value, str) or not POSITIVE_INTEGER.fullmatch(value)
           for value in (run_id, run_attempt)):
        raise ValueError("Expected a positive deployment run ID and attempt")


def prepare(remote, site, backup, commit, artifact_digest, run_id, run_attempt, verify_previous=None):
    validate_run(run_id, run_attempt)
    _, manifest = verified_artifact(site, commit, artifact_digest)
    require_transaction(remote, {None})
    old_manifest = remote.read(MANIFEST)
    if verify_previous is not None:
        verify_previous(old_manifest)
    old = previous_files(old_manifest)
    new_checksums = previous_files(manifest)
    paths = old.keys() | new_checksums.keys()
    before = {path: old.get(path) for path in paths}
    after = {path: new_checksums.get(path) for path in paths}
    before[MANIFEST], after[MANIFEST] = digest(old_manifest), digest(manifest)
    plan = {"schema": DELTA_SCHEMA, "commit": commit, "run_id": run_id,
            "run_attempt": run_attempt, "before": before, "after": after}
    remote.metrics.plan(plan)
    affected = affected_paths(plan)
    contents = {MANIFEST: old_manifest}
    for path in sorted(affected - {MANIFEST}):
        data = remote.read(path)
        if path in old:
            if digest(data) != old[path]:
                raise ValueError(f"Published release differs from its manifest: {path}. Restore the backup first.")
        elif data is not None:
            if old_manifest is not None or path != "index.html" or b"noindex" not in data.lower():
                raise ValueError(f"Unmanaged file would be overwritten: {path}")
        before[path] = digest(data)
        contents[path] = data
    plan["directories"] = {path: remote.directory_present(path)
                           for path in sorted(parent_directories(affected))}
    backup.mkdir(parents=True, exist_ok=False)
    for path, data in contents.items():
        if data is not None:
            target = backup / "files" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    (backup / "manifest-after.json").write_bytes(manifest)
    (backup / "plan.json").write_bytes(json_bytes(plan))
    load_backup(backup)
    print(f"Prepared recovery backup for deployment of {commit} ({len(affected)} affected paths including manifest)")


def load_backup(backup):
    plan_path = backup / "plan.json"
    if backup.is_symlink() or plan_path.is_symlink() or not plan_path.is_file():
        raise ValueError("Invalid recovery plan file")
    plan = json.loads(plan_path.read_bytes(), object_pairs_hook=unique_object)
    fields = {"commit", "run_id", "run_attempt", "before", "after", "directories"}
    if not isinstance(plan, dict) or set(plan) not in (fields, fields | {"schema"}):
        raise ValueError("Invalid recovery plan structure")
    if "schema" in plan and (type(plan["schema"]) is not int or plan["schema"] != DELTA_SCHEMA):
        raise ValueError("Unsupported recovery plan schema")
    expected_entries = {"plan.json", "files"}
    if plan.get("schema") == DELTA_SCHEMA:
        expected_entries.add("manifest-after.json")
    if {path.name for path in backup.iterdir()} - expected_entries:
        raise ValueError("Unexpected recovery backup inventory")
    validate_run(plan["run_id"], plan["run_attempt"])
    before, after = plan["before"], plan["after"]
    if (not isinstance(plan["commit"], str) or not SHA.fullmatch(plan["commit"])
            or not isinstance(before, dict) or not isinstance(after, dict)
            or before.keys() != after.keys() or MANIFEST not in before):
        raise ValueError("Invalid recovery plan")
    for path in before:
        managed_path(path)
        for checksum in (before[path], after[path]):
            if checksum is not None and (not isinstance(checksum, str) or not DIGEST.fullmatch(checksum)):
                raise ValueError("Invalid recovery checksum")
        if before[path] is None and after[path] is None:
            raise ValueError(f"Unexpected empty recovery entry: {path}")

    # Verify the plan against the exact saved file inventory, not just entries
    # that happen to be listed in the plan.
    affected = affected_paths(plan)
    saved_directory = backup / "files"
    saved = dict(regular_files(saved_directory)) if saved_directory.exists() or saved_directory.is_symlink() else {}
    if saved.keys() != {path for path in affected if before[path] is not None}:
        raise ValueError("Recovery backup file inventory differs from the plan")
    contents = {path: saved[path].read_bytes() if path in saved else None for path in affected}
    for path, data in contents.items():
        if digest(data) != before[path]:
            raise ValueError(f"Incorrect recovery backup checksum: {path}")

    old_files = {path: checksum for path, checksum in before.items()
                 if path != MANIFEST and checksum is not None}
    if contents[MANIFEST] is None:
        if old_files and (old_files.keys() != {"index.html"}
                          or b"noindex" not in contents["index.html"].lower()):
            raise ValueError("Invalid first-deployment backup")
    elif previous_files(contents[MANIFEST]) != old_files:
        raise ValueError("Recovery plan differs from the previous release manifest")
    new_files = {path: checksum for path, checksum in after.items()
                 if path != MANIFEST and checksum is not None}
    intended = release_manifest(new_files, plan["commit"])
    if digest(intended) != after[MANIFEST]:
        raise ValueError("Recovery plan differs from the intended release manifest")
    if plan.get("schema") == DELTA_SCHEMA:
        intended_path = backup / "manifest-after.json"
        if (intended_path.is_symlink() or not intended_path.is_file()
                or intended_path.read_bytes() != intended):
            raise ValueError("Recovery backup differs from the intended release manifest")
    directories = plan.get("directories")
    if (not isinstance(directories, dict) or directories.keys() != parent_directories(affected)
            or any(not isinstance(existed, bool) for existed in directories.values())):
        raise ValueError("Recovery plan differs from the expected directory inventory")
    # A recorded existing file or directory cannot have a missing parent.
    existing = (set(old_files) & affected) | {path for path, existed in directories.items() if existed}
    # A directory containing an unchanged previously managed file was also present.
    old_directories = parent_directories(old_files)
    if any(not existed and path in old_directories for path, existed in directories.items()):
        raise ValueError("Recovery plan contains an inconsistent previous directory state")
    if any(not directories[parent] for parent in parent_directories(existing)):
        raise ValueError("Recovery plan contains an inconsistent previous directory state")
    return plan, contents


def verify_backup_source(backup, commit, run_id, run_attempt):
    plan, _ = load_backup(backup)
    if (plan["commit"], plan["run_id"], plan["run_attempt"]) != (commit, run_id, run_attempt):
        raise ValueError("Recovery backup does not match the requested deployment run")


def publish(remote, site, backup, commit, artifact_digest, before_apply=None):
    with remote.metrics.phase("preparation_backup"):
        plan, _ = load_backup(backup)
        new, manifest = verified_artifact(site, commit, artifact_digest)
        # Both the build and plan have already validated their full manifests.
        if plan["commit"] != commit or digest(manifest) != plan["after"][MANIFEST]:
            raise ValueError("Site artifact does not match the recovery plan")
        new[MANIFEST] = manifest
        require_transaction(remote, {None})
        remote.metrics.plan(plan)
        after = {path: new.get(path) for path in sorted(affected_paths(plan))}
        for path, data in after.items():
            if digest(remote.read(path)) != plan["before"][path]:
                raise ValueError(f"Site artifact or remote state changed after backup: {path}")
        expected_directories = {path: {existed} for path, existed in plan["directories"].items()}
        remote.verify_directories(expected_directories)
    remote.apply(after, {path: {plan["before"][path]} for path in after},
                 transaction_marker(plan), {None}, expected_directories,
                 (lambda: before_apply(plan)) if before_apply is not None else None)
    print(f"Published and verified {commit}; awaiting HTTP verification")


def restore(remote, backup, before_apply=None):
    with remote.metrics.phase("preparation_backup"):
        plan, contents = load_backup(backup)
        remote.metrics.plan(plan, "before")
        marker = transaction_marker(plan)
        pending = require_transaction(remote, {None, marker})
        # Without the matching marker there must be a complete before or after state.
        # With it, individual paths may be in either recorded state after a partial operation.
        if pending is None:
            manifest_checksum = digest(remote.read(MANIFEST))
            states = [state for state in ("before", "after") if plan[state][MANIFEST] == manifest_checksum]
            if not states:
                raise ValueError("Remote release manifest differs from both recovery states")
        else:
            states = ("before", "after")
        expected = {path: {plan[state][path] for state in states} for path in contents}
        for path, checksums in expected.items():
            if digest(remote.read(path)) not in checksums:
                raise ValueError(f"Remote file differs from both recovery states: {path}")
        directories = plan["directories"]
        expected_directories = {path: {True} if existed else {False, True}
                                for path, existed in directories.items()}
        remote.verify_directories(expected_directories)
    remote.apply(contents, expected, marker, {None, marker}, expected_directories,
                 (lambda: before_apply(plan)) if before_apply is not None else None)
    remote.remove_created_directories(directories)
    remote.verify_restored_directories(directories)
    print(f"Restored the site state before deployment of {plan['commit']}; awaiting HTTP verification")


def finish(remote, backup, state):
    plan, _ = load_backup(backup)
    marker = transaction_marker(plan)
    require_transaction(remote, {None, marker})
    remote.metrics.plan(plan, state)
    with remote.metrics.phase("verification"):
        remote.verify({path: plan[state][path] for path in affected_paths(plan)})
        if state == "before":
            remote.verify_restored_directories(plan["directories"])
        else:
            # Each directory was present before or contains a new managed file.
            remote.verify_directories({path: {True} for path in plan["directories"]})
    with remote.metrics.phase("finalization"):
        if require_transaction(remote, {None, marker}) is not None:
            remote.remove_file(remote.root / PENDING)
    print(f"Completed production transaction for run {plan['run_id']} attempt {plan['run_attempt']}")


def verify_http_page(url, expected):
    with tempfile.TemporaryDirectory() as directory:
        body = Path(directory) / "response"
        response = subprocess.run([
            "curl", "--fail", "--silent", "--show-error", "--retry", "3", "--max-time", "30",
            "--output", str(body), "--write-out", "%{http_code}", url,
        ], check=True, stdout=subprocess.PIPE, text=True)
        if response.stdout != "200":
            raise ValueError(f"Expected HTTP 200 from {url}, received {response.stdout}")
        if body.read_bytes() != expected:
            raise ValueError(f"HTTP response differs from the verified artifact: {url}")
    print(f"Verified HTTP 200 and content: {url}")


def smoke(site, revision, allow_missing=False):
    query = urlencode({"revision": revision})
    for route in ("/", "/en/", "/ru/"):
        page = site / route.strip("/") / "index.html"
        if allow_missing and not page.exists():
            continue
        verify_http_page(f"https://{HOST}{route}?{query}", page.read_bytes())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start-recovery-metrics")
    start.add_argument("--metrics-file", type=Path, required=True)
    for name in ("artifact-digest", "prepare", "publish", "restore", "finish", "verify-backup", "smoke"):
        command = commands.add_parser(name)
        if name in ("prepare", "publish", "restore", "finish", "verify-backup"):
            command.add_argument("--backup", type=Path, required=True)
        if name in ("artifact-digest", "prepare", "publish", "smoke"):
            command.add_argument("--site", type=Path, required=True)
        if name in ("artifact-digest", "prepare", "publish", "verify-backup"):
            command.add_argument("--commit", required=True)
        if name in ("prepare", "publish"):
            command.add_argument("--artifact-digest", required=True)
        if name in ("prepare", "verify-backup"):
            command.add_argument("--run-id", required=True)
            command.add_argument("--run-attempt", required=True)
        if name == "finish":
            command.add_argument("--state", choices=("before", "after"), required=True)
            command.add_argument("--record-id", type=int, required=True)
        if name in ("prepare", "publish", "restore", "finish"):
            command.add_argument("--metrics-file", type=Path)
            command.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"),
                                 required=not os.environ.get("GITHUB_REPOSITORY"))
        if name == "smoke":
            command.add_argument("--revision", required=True)
            command.add_argument("--allow-missing", action="store_true")
    args = parser.parse_args()
    if args.command == "start-recovery-metrics":
        DeploymentMetrics().start_recovery(args.metrics_file)
        return
    if args.command == "artifact-digest":
        print(digest(release(file_map(args.site), args.commit)))
        return
    if args.command == "verify-backup":
        verify_backup_source(args.backup, args.commit, args.run_id, args.run_attempt)
        return
    if args.command == "smoke":
        smoke(args.site, args.revision, args.allow_missing)
        return
    # All production entry points share release identity checks and the lock.
    if __package__:
        from . import production_integrity as integrity
    else:
        import production_integrity as integrity
    github = integrity.GitHub(args.repo)
    metrics = DeploymentMetrics()
    previous_metrics = metrics.previous_steps(args.command, args.metrics_file)
    try:
        with connect(metrics) as remote:
            if args.command == "prepare":
                integrity.prepare_release(github, remote, args.site, args.backup, args.commit,
                                          args.artifact_digest, args.run_id, args.run_attempt)
            elif args.command == "publish":
                integrity.publish_release(github, remote, args.site, args.backup,
                                          args.commit, args.artifact_digest)
            elif args.command == "restore":
                integrity.restore_release(github, remote, args.backup)
            else:
                integrity.resume_release(github, remote, args.backup, args.state, args.record_id)
    finally:
        metrics.report(args.command, args.metrics_file, previous_metrics)


if __name__ == "__main__":
    main()
