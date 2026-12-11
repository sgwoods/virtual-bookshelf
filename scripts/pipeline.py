#!/usr/bin/env python3
"""Everyday local actions, from the command line or the review page's buttons.

Usage:
    python3 scripts/pipeline.py status    # counts, branch, unpublished data
    python3 scripts/pipeline.py update    # get the latest from GitHub (main)
    python3 scripts/pipeline.py retry     # re-run weak/none lookups (uses the network)
    python3 scripts/pipeline.py apply     # fold review decisions into data/resolved.csv
    python3 scripts/pipeline.py build     # build the site into _site/
    python3 scripts/pipeline.py test      # run the test suite
    python3 scripts/pipeline.py publish_main   # publish: test, commit data, push to main
    python3 scripts/pipeline.py publish   # older route: data on a review branch + pull request
    python3 scripts/pipeline.py save      # apply, then publish_main
    python3 scripts/pipeline.py finish    # apply → build → publish_main, then preview
    python3 scripts/pipeline.py backup    # zip the private local files into Downloads (moving Macs)
    python3 scripts/pipeline.py restore   # unpack the newest such zip from Downloads

`publish_main` is what the review page's Publish button runs: it writes web-sized
copies of your published images to site_images/ and their sources to
data/images.csv, runs the tests (and stops, pushing nothing, if they fail),
commits the data files on main, brings in GitHub's latest, and pushes. The
site's own CI runs the tests again before it deploys. Only data goes this way;
code changes still arrive as reviewed pull requests.

Publishing only ever adds data/books.csv, data/resolved.csv, data/overrides.csv,
data/images.csv and site_images/ — never shelf photos, full-size originals
(images/), credentials or data/reading.csv.

Standard library only.
"""
from __future__ import annotations

import csv, re, shutil, subprocess, sys, zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
REPO_URL = "https://github.com/sgwoods/virtual-bookshelf"
DATA_FILES = ("data/books.csv", "data/resolved.csv", "data/overrides.csv",
              "data/images.csv", "site_images")   # the last two: your published images
Log = Callable[[str], None]


# ---------------------------------------------------------------- helpers
def run(cmd: list[str], log: Log) -> bool:
    """Run a command in the repo, streaming its output to log. True if it succeeded."""
    log("$ " + " ".join(c if " " not in c else repr(c) for c in cmd))
    try:
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, bufsize=1)
    except OSError as e:
        log(f"could not start: {e}")
        return False
    with p.stdout:
        for line in p.stdout:
            log(line.rstrip("\n"))
    return p.wait() == 0


def git(*args: str) -> str:
    """Quiet git query; returns stdout ('' on failure)."""
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def branch() -> str:
    return git("rev-parse", "--abbrev-ref", "HEAD")


def data_changes() -> list[str]:
    """Data files with uncommitted changes (modified or new)."""
    out = git("status", "--porcelain", "--untracked-files=all", "--", *DATA_FILES)
    return [line[3:] for line in out.splitlines() if line.strip()]


def review_branch_name(now: datetime | None = None) -> str:
    return f"review-{(now or datetime.now()):%Y%m%d-%H%M}"


def compare_url(br: str) -> str:
    return f"{REPO_URL}/compare/main...{br}?expand=1"


def status() -> dict:
    """Numbers for the review page header and `pipeline.py status`."""
    res = ROOT / "data/resolved.csv"
    ov = ROOT / "data/overrides.csv"
    lookup = Counter(r.get("status") or "?" for r in csv.DictReader(open(res, encoding="utf-8"))) if res.exists() else Counter()
    decisions = sum(1 for _ in csv.DictReader(open(ov, encoding="utf-8"))) if ov.exists() else 0
    return {"lookup": dict(lookup), "decisions": decisions, "branch": branch(),
            "unpublished": data_changes()}


# ---------------------------------------------------------------- actions
def update(log: Log) -> bool:
    """Switch to main and fast-forward it from GitHub."""
    changes, br = data_changes(), branch()
    if changes:
        log(f"Not updating: review data not yet published on '{br}': {', '.join(changes)}.")
        log("Publish it first (Save & push), then update.")
        return False
    if br != "main" and not run(["git", "switch", "main"], log):
        return False
    return run(["git", "pull", "--ff-only"], log)


def behind() -> int:
    """How many commits GitHub's main has that this checkout does not (fetches first).
    -1 if GitHub could not be reached."""
    r = subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT, capture_output=True, text=True)
    if r.returncode != 0:
        return -1
    n = git("rev-list", "--count", "HEAD..origin/main")
    return int(n) if n.isdigit() else -1


def update_code(log: Log) -> bool:
    """Bring in the newest version from GitHub without disturbing review work.

    On main: fast-forward. On a review branch with nothing unpublished: back to
    main and fast-forward. On a review branch with unpublished data: merge main
    into it, so the data stays where it is."""
    if not run(["git", "fetch", "origin", "main"], log):
        return False
    br = branch()
    if br == "main":
        return run(["git", "merge", "--ff-only", "origin/main"], log)
    if not data_changes():
        return run(["git", "switch", "main"], log) and run(["git", "merge", "--ff-only", "origin/main"], log)
    log(f"Keeping your unpublished review data on '{br}' and bringing the new version into it.")
    return run(["git", "merge", "--no-edit", "origin/main"], log)


def retry(log: Log) -> bool:
    return run([PY, "scripts/resolve.py", "--retry"], log)


def apply(log: Log) -> bool:
    return run([PY, "scripts/resolve.py"], log)


def build(log: Log) -> bool:
    """Local preview build: includes your own images/ (CI builds without them)."""
    return run([PY, "scripts/build_site.py", "--local-images"], log)


def test(log: Log) -> bool:
    return run([PY, "-m", "unittest", "discover", "-s", "tests"], log)


def publish(log: Log, message: str = "") -> bool:
    """Publish your images (web-sized copies + sources), then commit the data
    files on a review branch and push it."""
    import local_images
    local_images.export_published(ROOT, log)
    changes = data_changes()
    if not changes:
        log("Nothing to publish: no changes in " + ", ".join(DATA_FILES) + ".")
        return True
    br = branch()
    if br in ("main", "HEAD", ""):
        br = review_branch_name()
        if not run(["git", "switch", "-c", br], log):
            return False
    s = status()
    lk = s["lookup"]
    message = message or (f"Review pass: {s['decisions']} decisions; "
                          f"matched {lk.get('matched', 0)}, confirmed {lk.get('confirmed', 0)}, "
                          f"weak {lk.get('weak', 0)}, none {lk.get('none', 0)}")
    files = [f for f in DATA_FILES if (ROOT / f).exists() or git("ls-files", "--", f)]
    ok = (run(["git", "add", "-A", "--", *files], log)
          and run(["git", "commit", "-m", message, "--", *files], log)
          and run(["git", "push", "-u", "origin", br], log))
    if ok:
        log("")
        log("Pushed. Open the pull request here:")
        log(compare_url(br))
    return ok


PHOTO_NAME = re.compile(r"^IMG_\d+\.(heic|jpe?g|png)$", re.I)


def shelf_photo_names() -> set[str]:
    """The shelf photos the catalogue was read from (data/drive_files.tsv), e.g. 'IMG_8879'."""
    f = ROOT / "data/drive_files.tsv"
    return {line.split("\t")[0] for line in open(f, encoding="utf-8") if line.strip()} if f.exists() else set()


def import_photos(log: Log) -> bool:
    """Shelf photos from Downloads into photos/, converted for the review page.

    Looks in the newest Drive download .zip files, in folders directly inside
    Downloads (an unzipped Drive download), and at loose files — but only takes
    photos whose names are listed in data/drive_files.tsv, so other pictures in
    Downloads are never touched. Converts each with macOS `sips` to
    photos/jpg/NAME.jpg (for zooming) and NAME_small.jpg (1600 px, for cards).
    photos/ is git-ignored; the photos stay private."""
    import local_images
    wanted = shelf_photo_names()
    dl, raw, jpg = local_images.downloads_dir(), ROOT / "photos/raw", ROOT / "photos/jpg"
    raw.mkdir(parents=True, exist_ok=True)
    jpg.mkdir(parents=True, exist_ok=True)

    def ours(name: str) -> bool:
        return bool(PHOTO_NAME.match(name)) and Path(name).stem in wanted

    found = {}                                     # stem -> source description
    if dl.is_dir():
        zips = sorted((p for p in dl.glob("*.zip") if p.is_file()), key=lambda p: -p.stat().st_mtime)
        for z in zips[:3]:
            try:
                with zipfile.ZipFile(z) as zf:
                    for m in zf.namelist():
                        name = Path(m).name
                        if ours(name) and Path(name).stem not in found:
                            (raw / name).write_bytes(zf.read(m))
                            found[Path(name).stem] = z.name
            except zipfile.BadZipFile:
                log(f"{z.name}: not a readable zip, skipped")
        for folder in [dl] + sorted(p for p in dl.iterdir() if p.is_dir()):
            for p in folder.iterdir() if folder.is_dir() else []:
                if p.is_file() and ours(p.name) and p.stem not in found:
                    shutil.copyfile(p, raw / p.name)
                    found[p.stem] = folder.name
    for src in sorted(set(found.values())):
        log(f"{src}: {sum(1 for v in found.values() if v == src)} shelf photos")
    have = {p.stem for p in raw.iterdir() if ours(p.name)}
    if not have:
        log("No shelf photos found in Downloads. Open the Drive folder, choose Download all, "
            "and press Import shelf photos again once it has arrived.")
        return False
    missing = sorted(wanted - have)
    if missing:
        log(f"Not found yet: {', '.join(missing)}")
    sips = shutil.which("sips")
    made = 0
    for p in sorted(raw.iterdir()):
        if not ours(p.name):
            continue
        for out, size in ((jpg / f"{p.stem}.jpg", 4000), (jpg / f"{p.stem}_small.jpg", 1600)):
            if out.exists():
                continue
            if sips:
                r = subprocess.run(["sips", "-s", "format", "jpeg", "-Z", str(size), str(p), "--out", str(out)],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    log(f"could not convert {p.name}: {r.stderr.strip()[:200]}")
                    continue
            elif p.suffix.lower() in (".jpg", ".jpeg"):
                shutil.copyfile(p, out)
            else:
                continue
            made += 1
    log(f"Shelf photos ready: {len(list(jpg.glob('*_small.jpg')))} of {len(wanted)} "
        f"(converted {made} files) in photos/jpg/")
    return True


def preview(log: Log) -> bool:
    page = ROOT / "_site/index.html"
    if sys.platform == "darwin" and page.exists():
        return run(["open", str(page)], log)
    log(f"Preview: {page}")
    return True


STEPS: dict[str, Callable[[Log], bool]] = {
    "update": update, "retry": retry, "apply": apply, "build": build,
    "test": test, "publish": publish,
}


def fold_decisions(log: Log) -> None:
    """Make sure every decision in data/overrides.csv is reflected in
    data/resolved.csv (the one-book page does this as you go; decisions made in
    the older list view are folded in here). No network."""
    import csv
    import resolve
    ov_path, res_path = ROOT / "data/overrides.csv", ROOT / "data/resolved.csv"
    if not (ov_path.exists() and res_path.exists()):
        return
    ov = {r["row_id"]: r for r in csv.DictReader(open(ov_path, encoding="utf-8"))}
    with open(res_path, encoding="utf-8") as f:
        rd = csv.DictReader(f)
        fields, rows = rd.fieldnames or [], list(rd)
    if not ov or "row_id" not in fields:
        return
    out = [{k: v for k, v in resolve.apply_override(r, ov[r["row_id"]]).items() if k in fields}
           if r["row_id"] in ov else r for r in rows]
    if out != rows:
        with open(res_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields); w.writeheader(); w.writerows(out)
        log(f"Applied {sum(a != b for a, b in zip(out, rows))} decision(s) to data/resolved.csv.")


def publish_main(log: Log, lock=None) -> bool:
    """Publish the review: images → tests → commit data on main → pull → push."""
    import local_images
    br = branch()
    if br != "main":
        log(f"Publishing goes from main, but this copy is on '{br}'. Use Get latest first.")
        return False
    fold_decisions(log)
    local_images.export_published(ROOT, log)
    if not data_changes():
        log("Nothing new to publish.")
        return True
    log("\n== tests")
    if not test(log):
        log("\nTests failed — nothing was published.")
        return False
    s = status()
    lk = s["lookup"]
    n = s['decisions']
    message = (f"Review: {n} decision{'s' if n != 1 else ''}; matched {lk.get('matched', 0)}, "
               f"confirmed {lk.get('confirmed', 0) + lk.get('confirmed-unlisted', 0)}, "
               f"to review {lk.get('weak', 0) + lk.get('none', 0)}")
    files = [f for f in DATA_FILES if (ROOT / f).exists() or git("ls-files", "--", f)]
    log("\n== publish")
    import contextlib
    with lock or contextlib.nullcontext():        # the review page holds off saving while git works
        return _commit_and_push(log, files, message)


def _commit_and_push(log: Log, files: list, message: str) -> bool:
    if not (run(["git", "add", "-A", "--", *files], log)
            and run(["git", "commit", "-m", message, "--", *files], log)):
        return False
    if not run(["git", "pull", "--rebase", "--autostash", "origin", "main"], log):
        log("Could not bring in GitHub's latest, so nothing was pushed. Your work is committed locally.")
        return False
    if not run(["git", "push", "origin", "HEAD:main"], log):
        return False
    log("\nPublished. The public site updates in a few minutes: https://sgwoods.github.io/virtual-bookshelf/")
    return True


def finish(log: Log) -> bool:
    """apply → build → publish_main (which runs the tests), stopping at the first failure; then preview."""
    for name in ("apply", "build", "publish_main"):
        log(f"\n== {name}")
        if not STEPS[name](log):
            log(f"\nStopped: '{name}' failed. Nothing after it ran.")
            return False
    preview(log)
    log("\nDone.")
    return True


def save(log: Log) -> bool:
    """apply → publish_main: fold decisions in, then publish."""
    return apply(log) and publish_main(log)


STEPS["finish"] = finish
STEPS["update_code"] = update_code
STEPS["import_photos"] = import_photos
STEPS["save"] = save
STEPS["publish_main"] = publish_main

# ---------------------------------------------------------------- moving to another Mac
# Everything that matters is on GitHub except these private, git-ignored files:
LOCAL_FILES = ("images", "data/reading.csv", "data/cache")
BACKUP_GLOB = "virtual-bookshelf-local-*.zip"


def backup(log: Log, when: datetime | None = None) -> bool:
    """Zip the private local files (your own cover/spine images with their
    originals and sources, reading notes, the lookup cache) into Downloads.
    Shelf photos are not included: they come back from Google Drive."""
    import local_images
    files = []
    for name in LOCAL_FILES:
        p = ROOT / name
        files += [f for f in sorted(p.rglob("*")) if f.is_file()] if p.is_dir() else ([p] if p.is_file() else [])
    out = local_images.downloads_dir() / f"virtual-bookshelf-local-{(when or datetime.now()):%Y%m%d-%H%M}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(f, f.relative_to(ROOT).as_posix())
        z.writestr("BACKUP.txt", f"virtual-bookshelf local files\nmade {datetime.now():%Y-%m-%d %H:%M}\n"
                                 f"code at {git('rev-parse', '--short', 'HEAD')}\nfiles {len(files)}\n"
                                 "Restore on the other Mac: put this zip in Downloads, then\n"
                                 "python3 scripts/pipeline.py restore  (or ⋯ → Restore local files)\n")
    n_img = sum(1 for f in files if f.parts[len(ROOT.parts)] == "images" and f.suffix != ".json")
    log(f"Backed up {len(files)} files ({n_img} images) to {out}")
    log("Copy it to the other Mac's Downloads folder (AirDrop, or the Drive folder with the shelf photos).")
    return True


def restore(log: Log) -> bool:
    """Unpack the newest backup zip from Downloads. Only the private local
    files are taken from it, and a file that already exists here is kept."""
    import local_images
    zips = sorted(local_images.downloads_dir().glob(BACKUP_GLOB), key=lambda p: p.stat().st_mtime)
    if not zips:
        log(f"No {BACKUP_GLOB} in {local_images.downloads_dir()}. On the old Mac run "
            "python3 scripts/pipeline.py backup (or ⋯ → Back up local files) and copy the zip here.")
        return False
    src = zips[-1]
    added = kept = 0
    with zipfile.ZipFile(src) as z:
        for info in z.infolist():
            name = info.filename
            parts = Path(name).parts
            if info.is_dir() or name.startswith("/") or ".." in parts or not parts:
                continue
            if not (parts[0] == "images" or name == "data/reading.csv" or name.startswith("data/cache/")):
                continue
            dest = ROOT / name
            if dest.exists():
                kept += 1
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(z.read(info))
            added += 1
    log(f"Restored {added} files from {src.name}" + (f"; kept {kept} that were already here" if kept else "") + ".")
    return True


STEPS["backup"] = backup
STEPS["restore"] = restore


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in (*STEPS, "status"):
        print(__doc__)
        sys.exit(2)
    if sys.argv[1] == "status":
        s = status()
        print(f"branch: {s['branch']}")
        print("lookup: " + "  ".join(f"{k} {v}" for k, v in sorted(s["lookup"].items())))
        print(f"review decisions: {s['decisions']}")
        print("unpublished data: " + (", ".join(s["unpublished"]) or "none"))
        return
    sys.exit(0 if STEPS[sys.argv[1]](print) else 1)


if __name__ == "__main__":
    main()
