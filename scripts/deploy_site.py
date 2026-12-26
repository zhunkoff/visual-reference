"""Stage and publish a validated site over SFTP, with a reversible backup."""

import argparse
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


def site_path(path):
    if path not in FIXED_FILES and not GUIDE_FILE.fullmatch(path):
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
    if not SHA.fullmatch(commit):
        raise ValueError("Expected a full source commit SHA")
    if not FIXED_FILES <= checksums.keys():
        raise ValueError("Invalid deployed release manifest")
    for path, checksum in checksums.items():
        site_path(path)
        if not DIGEST.fullmatch(checksum):
            raise ValueError("Invalid deployed file checksum")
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
    manifest = json.loads(data)
    release_manifest(manifest["files"], manifest["commit"])
    return manifest["files"]


def transaction_marker(plan):
    return json_bytes({
        "commit": plan["commit"], "run_id": plan["run_id"],
        "run_attempt": plan["run_attempt"], "plan_sha256": digest(json_bytes(plan)),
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


class RemoteSite:
    def __init__(self, sftp):
        self.sftp = sftp
        home = PurePosixPath(sftp.normalize("."))
        if not home.is_absolute():
            raise ValueError("SFTP home is not an absolute path")
        self.root = home / DOCUMENT_ROOT
        self.require_directory(self.root)

    def attrs(self, path):
        try:
            return self.sftp.lstat(str(path))
        except OSError as error:
            if error.errno == errno.ENOENT:
                return None
            raise

    def require_directory(self, path):
        # REALPATH follows every ancestor; reject any substituted parent as well
        # as a symlink at the final component. Repeat before each operation.
        attrs = self.attrs(path)
        if (attrs is None or not stat.S_ISDIR(attrs.st_mode)
                or self.sftp.normalize(str(path)) != str(path)):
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
        self.sftp.mkdir(str(path), mode=mode)
        self.require_directory(path)

    def directory(self, path, create=False):
        if path not in {".", "assets"}:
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
        entries = self.sftp.listdir(str(path))
        self.require_directory(path)
        return entries

    def read_file(self, path):
        if self.regular_file(path) is None:
            return None
        self.require_parent(path)
        with self.sftp.open(str(path), "rb") as handle:
            data = handle.read()
        if self.regular_file(path) is None:
            raise ValueError(f"SFTP file disappeared while reading: {path}")
        return data

    def read(self, path):
        destination = self.destination(path)
        return None if destination is None else self.read_file(destination)

    def stage_file(self, path, data):
        self.require_parent(path)
        with self.sftp.open(str(path), "xb+") as handle:
            handle.write(data)
            handle.chmod(0o644)
        if digest(self.read_file(path)) != digest(data):
            raise ValueError(f"Staged file verification failed: {path}")

    def rename(self, source, destination, overwrite=True):
        if self.regular_file(source) is None:
            raise ValueError(f"Missing staged source: {source}")
        self.regular_file(destination)
        self.require_parent(source)
        self.require_parent(destination)
        if overwrite:
            self.sftp.posix_rename(str(source), str(destination))
        else:
            self.sftp.rename(str(source), str(destination))

    def remove_file(self, path):
        if self.regular_file(path) is not None:
            self.require_parent(path)
            self.sftp.remove(str(path))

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
                self.sftp.rmdir(str(directory))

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
            self.verify({path: digest(data) for path, data in files.items()})
        finally:
            # Never follow a changed ancestor, even when cleaning up a failure.
            for path in temporary:
                self.remove_file(path)
            self.require_directory(stage)
            self.require_parent(stage)
            self.sftp.rmdir(str(stage))

    def verify(self, checksums):
        for path, checksum in checksums.items():
            if digest(self.read(path)) != checksum:
                raise ValueError(f"Published file verification failed: {path}")


@contextmanager
def connect():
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
            yield RemoteSite(sftp)


def validate_run(run_id, run_attempt):
    if not POSITIVE_INTEGER.fullmatch(run_id) or not POSITIVE_INTEGER.fullmatch(run_attempt):
        raise ValueError("Expected a positive deployment run ID and attempt")


def prepare(remote, site, backup, commit, artifact_digest, run_id, run_attempt):
    validate_run(run_id, run_attempt)
    new, manifest = verified_artifact(site, commit, artifact_digest)
    require_transaction(remote, {None})
    old_manifest = remote.read(MANIFEST)
    old = previous_files(old_manifest)
    before = {path: remote.read(path) for path in sorted(old.keys() | new.keys())}
    for path, checksum in old.items():
        if digest(before[path]) != checksum:
            raise ValueError(f"Published release differs from its manifest: {path}. Restore the backup first.")
    for path in new.keys() - old.keys():
        if before[path] is None:
            continue
        if old_manifest is not None or path != "index.html" or b"noindex" not in before[path].lower():
            raise ValueError(f"Unmanaged file would be overwritten: {path}")
    before[MANIFEST] = old_manifest
    after = {path: new.get(path) for path in before}
    after[MANIFEST] = manifest
    directories = {path: remote.directory_present(path) for path in sorted(parent_directories(before))}
    backup.mkdir(parents=True, exist_ok=False)
    for path, data in before.items():
        if data is not None:
            target = backup / "files" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    (backup / "plan.json").write_bytes(json_bytes({
        "commit": commit, "run_id": run_id, "run_attempt": run_attempt,
        "before": {path: digest(data) for path, data in before.items()},
        "after": {path: digest(data) for path, data in after.items()},
        "directories": directories,
    }))
    print(f"Prepared recovery backup for deployment of {commit} ({len(before)} paths)")


def load_backup(backup):
    plan_path = backup / "plan.json"
    if backup.is_symlink() or plan_path.is_symlink() or not plan_path.is_file():
        raise ValueError("Invalid recovery plan file")
    plan = json.loads(plan_path.read_bytes())
    validate_run(plan["run_id"], plan["run_attempt"])
    before, after = plan["before"], plan["after"]
    if not SHA.fullmatch(plan["commit"]) or before.keys() != after.keys() or MANIFEST not in before:
        raise ValueError("Invalid recovery plan")
    for path in before:
        managed_path(path)
        for checksum in (before[path], after[path]):
            if checksum is not None and not DIGEST.fullmatch(checksum):
                raise ValueError("Invalid recovery checksum")
        if before[path] is None and after[path] is None:
            raise ValueError(f"Unexpected empty recovery entry: {path}")

    # Verify the plan against the exact saved file inventory, not just entries
    # that happen to be listed in the plan.
    saved_directory = backup / "files"
    saved = dict(regular_files(saved_directory)) if saved_directory.exists() or saved_directory.is_symlink() else {}
    if saved.keys() != {path for path, checksum in before.items() if checksum is not None}:
        raise ValueError("Recovery backup file inventory differs from the plan")
    contents = {path: saved[path].read_bytes() if path in saved else None for path in before}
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
    if digest(release_manifest(new_files, plan["commit"])) != after[MANIFEST]:
        raise ValueError("Recovery plan differs from the intended release manifest")
    directories = plan.get("directories")
    if (not isinstance(directories, dict) or directories.keys() != parent_directories(before)
            or any(not isinstance(existed, bool) for existed in directories.values())):
        raise ValueError("Recovery plan differs from the expected directory inventory")
    # A recorded existing file or directory cannot have a missing parent.
    existing = set(old_files) | {path for path, existed in directories.items() if existed}
    if any(not directories[parent] for parent in parent_directories(existing)):
        raise ValueError("Recovery plan contains an inconsistent previous directory state")
    return plan, contents


def verify_backup_source(backup, commit, run_id, run_attempt):
    plan, _ = load_backup(backup)
    if (plan["commit"], plan["run_id"], plan["run_attempt"]) != (commit, run_id, run_attempt):
        raise ValueError("Recovery backup does not match the requested deployment run")


def publish(remote, site, backup, commit, artifact_digest, before_apply=None):
    plan, _ = load_backup(backup)
    new, manifest = verified_artifact(site, commit, artifact_digest)
    new[MANIFEST] = manifest
    if plan["commit"] != commit or not new.keys() <= plan["after"].keys():
        raise ValueError("Site artifact does not match the recovery plan")
    require_transaction(remote, {None})
    after = {path: new.get(path) for path in plan["after"]}
    for path, data in after.items():
        if digest(data) != plan["after"][path] or digest(remote.read(path)) != plan["before"][path]:
            raise ValueError(f"Site artifact or remote state changed after backup: {path}")
    expected_directories = {path: {existed} for path, existed in plan["directories"].items()}
    remote.verify_directories(expected_directories)
    remote.apply(after, {path: {checksum} for path, checksum in plan["before"].items()},
                 transaction_marker(plan), {None}, expected_directories, before_apply)
    print(f"Published and verified {commit}; awaiting HTTP verification")


def restore(remote, backup, before_apply=None):
    plan, contents = load_backup(backup)
    marker = transaction_marker(plan)
    require_transaction(remote, {None, marker})
    expected = {path: {plan["before"][path], plan["after"][path]} for path in contents}
    for path, checksums in expected.items():
        if digest(remote.read(path)) not in checksums:
            raise ValueError(f"Remote file differs from both recovery states: {path}")
    directories = plan["directories"]
    expected_directories = {path: {True} if existed else {False, True}
                            for path, existed in directories.items()}
    remote.verify_directories(expected_directories)
    remote.apply(contents, expected, marker, {None, marker}, expected_directories, before_apply)
    remote.remove_created_directories(directories)
    remote.verify_restored_directories(directories)
    print(f"Restored the site state before deployment of {plan['commit']}; awaiting HTTP verification")


def finish(remote, backup, state):
    plan, _ = load_backup(backup)
    marker = transaction_marker(plan)
    require_transaction(remote, {None, marker})
    remote.verify(plan[state])
    if state == "before":
        remote.verify_restored_directories(plan["directories"])
    else:
        # Each directory was present before or contains a new managed file.
        remote.verify_directories({path: {True} for path in plan["directories"]})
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
        if name in ("publish", "restore", "finish"):
            command.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"),
                                 required=not os.environ.get("GITHUB_REPOSITORY"))
        if name == "smoke":
            command.add_argument("--revision", required=True)
            command.add_argument("--allow-missing", action="store_true")
    args = parser.parse_args()
    if args.command == "artifact-digest":
        print(digest(release(file_map(args.site), args.commit)))
        return
    if args.command == "verify-backup":
        verify_backup_source(args.backup, args.commit, args.run_id, args.run_attempt)
        return
    if args.command == "smoke":
        smoke(args.site, args.revision, args.allow_missing)
        return
    with connect() as remote:
        if args.command == "prepare":
            prepare(remote, args.site, args.backup, args.commit, args.artifact_digest,
                    args.run_id, args.run_attempt)
        else:
            # Keep the mutating CLI entry points bound to the same exclusive
            # operation lifecycle for CI and manually saved recovery backups.
            if __package__:
                from . import production_integrity as integrity
            else:
                import production_integrity as integrity
            github = integrity.GitHub(args.repo)
            if args.command == "publish":
                integrity.publish_release(github, remote, args.site, args.backup,
                                          args.commit, args.artifact_digest)
            elif args.command == "restore":
                integrity.restore_release(github, remote, args.backup)
            else:
                integrity.resume_release(github, remote, args.backup, args.state, args.record_id)


if __name__ == "__main__":
    main()
