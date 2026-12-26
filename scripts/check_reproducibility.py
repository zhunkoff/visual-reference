"""Compare clean site builds with a validated root-path build in dist/."""

import fcntl
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from scripts import site
from scripts.deploy_site import regular_files


SOURCE_DIRECTORIES = ("scripts", "site", "latex", "materials", "sections")
CSS = "assets/site.css"


def inventory(directory: Path) -> dict[str, str]:
    return {name: sha256(path.read_bytes()).hexdigest()
            for name, path in regular_files(directory)}


def differences(reference: dict[str, str], candidate: dict[str, str], label: str) -> set[str]:
    missing = reference.keys() - candidate.keys()
    added = candidate.keys() - reference.keys()
    if missing or added:
        raise ValueError(f"{label}: different file inventories\n"
                         f"  missing: {sorted(missing)}\n  added: {sorted(added)}")
    return {name for name, digest in reference.items() if candidate[name] != digest}


def require_changes(reference: dict[str, str], candidate: dict[str, str],
                    expected: set[str], label: str) -> None:
    changed = differences(reference, candidate, label)
    unexpected = changed - expected
    unchanged = expected - changed
    if unexpected or unchanged:
        details = "\n".join(f"  {name}: {reference[name]} -> {candidate[name]}"
                            for name in sorted(unexpected))
        raise ValueError(f"{label}: unexpected hash changes\n{details}\n"
                         f"  expected changes missing: {sorted(unchanged)}")
    print(f"{label}: {len(reference)} paths, {len(changed)} expected differences", flush=True)


def clean_build(directory: Path, base: str, edit=None) -> Path:
    directory.mkdir()
    for name in SOURCE_DIRECTORIES:
        shutil.copytree(site.ROOT / name, directory / name,
                        copy_function=shutil.copy,
                        ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    if edit is not None:
        edit(directory)
    # Vary the source location, file mtimes and inherited epoch. Each run
    # starts with a new TeX cache and generates and validates its own dist/.
    env = os.environ | {"BASE_PATH": base, "SOURCE_DATE_EPOCH": "1700000000"}
    print(f"Building variant {directory.name} for {base}", flush=True)
    subprocess.run([sys.executable, "scripts/site.py", "build"], cwd=directory, env=env, check=True)
    return directory / "dist"


def edit_css(directory: Path) -> None:
    with (directory / "site" / "site.css").open("ab") as css:
        css.write(b"\n/* Reproducibility check */\n")


def edit_material(directory: Path, slug: str) -> None:
    source = directory / "materials" / slug / "guide.tex"
    # Add a visible test-only mark at a fixed page position. This works
    # independently of the guide's drawing commands, colors and layout.
    mark = (r"\AddToHook{shipout/foreground}{\begingroup\setlength{\unitlength}{1pt}"
            r"\put(20,-80){\ifdefined\color\color[rgb]{1,0,1}\fi\rule{20mm}{15mm}}\endgroup}")
    source.write_text(mark + "\n" + source.read_text(encoding="utf-8"), encoding="utf-8")


def css_changes(reference: Path, candidate: Path, before: dict[str, str],
                after: dict[str, str]) -> set[str]:
    expected = {CSS}
    # Issue #107 will version the stylesheet link with the CSS content hash.
    # Permit exactly that dependent HTML substitution once it is implemented.
    old_hash = before[CSS].encode()
    new_hash = after[CSS].encode()
    versioned_href = re.compile(rb'href="/' + re.escape(CSS.encode()) + rb'\?[^"\n]*='
                                + old_hash + rb'(?=[&"])[^"\n]*"')
    for name in before:
        if not name.endswith(".html"):
            continue
        original = (reference / name).read_bytes()
        updated = versioned_href.sub(lambda match: match[0].replace(old_hash, new_hash), original)
        if updated != original:
            expected.add(name)
            if (candidate / name).read_bytes() != updated:
                raise ValueError(f"CSS change: unexpected HTML difference in {name}")
    return expected


def check_preview(work: Path, baseline: dict[str, str]) -> None:
    preview = clean_build(work / "preview", "/preview")
    preview_inventory = inventory(preview)
    expected = {name for name in baseline if name.endswith(".html")}
    require_changes(baseline, preview_inventory, expected, "Base path override")

    repeated = clean_build(work / "preview-independent", "/preview")
    require_changes(preview_inventory, inventory(repeated), set(), "Independent preview build")


def check_reproducibility() -> None:
    reference = site.DIST
    site.BUILD.mkdir(exist_ok=True)
    with ((site.BUILD / "site.lock").open("a") as lock,
          tempfile.TemporaryDirectory(prefix="reproducibility-", dir=site.BUILD) as temporary):
        # A concurrent root build must not replace the reference during comparisons.
        fcntl.flock(lock, fcntl.LOCK_SH)
        baseline = inventory(reference)
        if not baseline:
            raise ValueError("Build and check the root-path site before running this check")
        work = Path(temporary)
        repeated = clean_build(work / "independent", "/")
        require_changes(baseline, inventory(repeated), set(), "Independent clean build")

        css = clean_build(work / "changed-css", "/", edit_css)
        css_inventory = inventory(css)
        require_changes(baseline, css_inventory, css_changes(reference, css, baseline, css_inventory), "CSS change")

        sample = site.catalog_preview_guides(site.read_guides())[0]
        material = clean_build(work / "changed-material", "/",
                               lambda directory: edit_material(directory, sample.slug))
        expected = {sample.route(language) + sample.filename(language, extension)
                    for language in site.LANGUAGES for extension in ("pdf", "svg", "png")}
        # This sample appears in the shared catalog preview in both languages.
        expected.update(f"{language}/catalog.png" for language in site.LANGUAGES)
        require_changes(baseline, inventory(material), expected, "Single material change")
        for language in site.LANGUAGES:
            name = sample.route(language) + sample.filename(language, "pdf")
            document, instance = site.pdf_trailer_ids(reference / name)
            changed_document, changed_instance = site.pdf_trailer_ids(material / name)
            if changed_document != document or changed_instance == instance:
                raise ValueError(f"{name}: expected stable document ID and a new instance ID")

        check_preview(work, baseline)


if __name__ == "__main__":
    try:
        check_reproducibility()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"reproducibility: {error}")
