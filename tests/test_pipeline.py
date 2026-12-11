"""pipeline.py git steps, against a throwaway repository and a local 'origin'.

Checks that publishing never commits to main, only ever adds the three data
files, and that updating refuses to run over unpublished review data.

Run:  python3 -m unittest discover -s tests
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import pipeline  # noqa: E402


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which("git"), "git not installed")
class Publish(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        origin, work = self.tmp / "origin.git", self.tmp / "work"
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(origin))
        sh(self.tmp, "git", "init", "-q", "-b", "main", str(work))
        for k, v in (("user.name", "Test"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")):
            sh(work, "git", "config", k, v)
        (work / "data").mkdir()
        for f in ("books.csv", "resolved.csv"):
            (work / "data" / f).write_text("a,b\n1,2\n")
        (work / "notes.txt").write_text("not data\n")
        sh(work, "git", "add", ".")
        sh(work, "git", "commit", "-q", "-m", "start")
        sh(work, "git", "remote", "add", "origin", str(origin))
        sh(work, "git", "push", "-q", "-u", "origin", "main")
        self.work, self._root = work, pipeline.ROOT
        pipeline.ROOT = work
        self.log = []

    def tearDown(self):
        pipeline.ROOT = self._root
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_nothing_to_publish(self):
        self.assertTrue(pipeline.publish(self.log.append))
        self.assertEqual(pipeline.branch(), "main")
        self.assertIn("Nothing to publish", "\n".join(self.log))

    def test_publish_goes_to_a_review_branch_with_data_only(self):
        (self.work / "data/resolved.csv").write_text("a,b\n1,3\n")
        (self.work / "data/overrides.csv").write_text("row_id,decision\nx,accept\n")
        (self.work / "notes.txt").write_text("changed but not data\n")
        self.assertTrue(pipeline.publish(self.log.append, "review"))
        br = pipeline.branch()
        self.assertTrue(br.startswith("review-"), br)
        changed = sh(self.work, "git", "show", "--name-only", "--format=", "HEAD").split()
        self.assertEqual(sorted(changed), ["data/overrides.csv", "data/resolved.csv"])
        self.assertEqual(sh(self.work, "git", "rev-parse", "main"), sh(self.work, "git", "rev-parse", "origin/main"),
                         "main must not move")
        self.assertEqual(sh(self.work, "git", "rev-parse", "HEAD"), sh(self.work, "git", "rev-parse", f"origin/{br}"))
        self.assertIn(pipeline.compare_url(br), self.log)
        self.assertIn("notes.txt", sh(self.work, "git", "status", "--porcelain"))

    def test_publish_includes_published_images_not_originals(self):
        import local_images
        d = self.work / "images" / "IMG_1__shelf__1"
        d.mkdir(parents=True)
        (d / "cover.jpg").write_bytes(b"\xff\xd8crop")
        (d / "cover.orig.jpg").write_bytes(b"\xff\xd8original")
        (d / "meta.json").write_text('{"cover": {"published": true, "page_url": "https://www.ebay.com/itm/1"}}')
        (self.work / ".gitignore").write_text("images/\n")
        self.assertTrue(pipeline.publish(self.log.append, "images"))
        changed = sorted(sh(self.work, "git", "show", "--name-only", "--format=", "HEAD").split())
        self.assertEqual(changed, ["data/images.csv", "site_images/IMG_1__shelf__1/cover.jpg"])

    def test_publish_still_works_when_sips_cannot_read_an_image(self):
        # On a Mac, sips refuses files it cannot read; publishing copies them as they are instead of failing.
        import os
        fake = self.tmp / "bin"
        fake.mkdir()
        (fake / "sips").write_text("#!/bin/sh\nexit 13\n")
        (fake / "sips").chmod(0o755)
        os.environ["PATH"] = f"{fake}{os.pathsep}{os.environ['PATH']}"
        self.addCleanup(os.environ.__setitem__, "PATH", os.environ["PATH"].split(os.pathsep, 1)[1])
        self.test_publish_includes_published_images_not_originals()

    def advance_origin(self, name="new.txt"):
        """Someone (me, via a merged PR) pushes a new commit to GitHub's main."""
        other = self.tmp / "other"
        if not other.exists():
            sh(self.tmp, "git", "clone", "-q", str(self.tmp / "origin.git"), str(other))
            for k, v in (("user.name", "Other"), ("user.email", "o@example.com"), ("commit.gpgsign", "false")):
                sh(other, "git", "config", k, v)
        sh(other, "git", "pull", "-q")
        (other / name).write_text("new version\n")
        sh(other, "git", "add", name)
        sh(other, "git", "commit", "-q", "-m", "new version")
        sh(other, "git", "push", "-q")

    def test_behind_counts_new_commits_on_github(self):
        self.assertEqual(pipeline.behind(), 0)
        self.advance_origin()
        self.assertEqual(pipeline.behind(), 1)

    def test_update_code_on_main_with_unpublished_data(self):
        (self.work / "data/resolved.csv").write_text("a,b\n7,7\n")
        self.advance_origin()
        self.assertTrue(pipeline.update_code(self.log.append))
        self.assertTrue((self.work / "new.txt").exists())
        self.assertEqual((self.work / "data/resolved.csv").read_text(), "a,b\n7,7\n", "review data untouched")
        self.assertEqual(pipeline.behind(), 0)

    def test_update_code_on_review_branch_keeps_unpublished_data_there(self):
        (self.work / "data/resolved.csv").write_text("a,b\n1,3\n")
        pipeline.publish(self.log.append, "review")
        br = pipeline.branch()
        (self.work / "data/overrides.csv").write_text("row_id,decision\nx,accept\ny,accept\n")
        self.advance_origin()
        self.assertTrue(pipeline.update_code(self.log.append))
        self.assertEqual(pipeline.branch(), br)
        self.assertTrue((self.work / "new.txt").exists())
        self.assertIn("y,accept", (self.work / "data/overrides.csv").read_text())

    def test_update_code_returns_to_main_when_nothing_is_unpublished(self):
        (self.work / "data/resolved.csv").write_text("a,b\n1,3\n")
        pipeline.publish(self.log.append, "review")
        self.advance_origin()
        self.assertTrue(pipeline.update_code(self.log.append))
        self.assertEqual(pipeline.branch(), "main")
        self.assertTrue((self.work / "new.txt").exists())

    def downloads(self):
        import os
        dl = self.tmp / "Downloads"
        dl.mkdir(exist_ok=True)
        os.environ["VB_DOWNLOADS"] = str(dl)
        self.addCleanup(os.environ.pop, "VB_DOWNLOADS", None)
        (self.work / "data/drive_files.tsv").write_text("IMG_8879\tid1\nIMG_8880\tid2\nIMG_8881\tid3\n")
        return dl

    def test_import_shelf_photos_from_a_drive_download(self):
        import zipfile
        dl = self.downloads()
        with zipfile.ZipFile(dl / "Books 20261030-20261031T151149Z-1-001.zip", "w") as z:
            z.writestr("Books 20261030/IMG_8879.jpg", b"\xff\xd8one")
            z.writestr("Books 20261030/IMG_8880.JPG", b"\xff\xd8two")
            z.writestr("Books 20261030/IMG_9999.jpg", b"\xff\xd8not ours")
            z.writestr("Books 20261030/notes.txt", b"not a photo")
        self.assertTrue(pipeline.import_photos(self.log.append))
        raw = sorted(p.name for p in (self.work / "photos/raw").iterdir())
        self.assertEqual(raw, ["IMG_8879.jpg", "IMG_8880.JPG"])
        if not shutil.which("sips"):          # Linux CI: JPEGs are copied as they are
            names = sorted(p.name for p in (self.work / "photos/jpg").iterdir())
            self.assertEqual(names, ["IMG_8879.jpg", "IMG_8879_small.jpg", "IMG_8880.jpg", "IMG_8880_small.jpg"])
        self.assertIn("Not found yet: IMG_8881", "\n".join(self.log))

    def test_import_from_an_unzipped_folder_and_never_other_pictures(self):
        dl = self.downloads()
        (dl / "Books 20261030").mkdir()
        (dl / "Books 20261030" / "IMG_8881.jpg").write_bytes(b"\xff\xd8three")
        (dl / "IMG_7111.jpg").write_bytes(b"\xff\xd8a personal photo")
        (dl / "Other").mkdir()
        (dl / "Other" / "IMG_7232.jpg").write_bytes(b"\xff\xd8another")
        self.assertTrue(pipeline.import_photos(self.log.append))
        self.assertEqual(sorted(p.name for p in (self.work / "photos/raw").iterdir()), ["IMG_8881.jpg"])

    def test_import_says_what_to_do_when_nothing_is_there(self):
        import os
        (self.tmp / "Empty").mkdir()
        os.environ["VB_DOWNLOADS"] = str(self.tmp / "Empty")
        self.addCleanup(os.environ.pop, "VB_DOWNLOADS", None)
        self.assertFalse(pipeline.import_photos(self.log.append))
        self.assertIn("Download all", "\n".join(self.log))

    def test_update_refuses_over_unpublished_data(self):
        (self.work / "data/resolved.csv").write_text("a,b\n9,9\n")
        self.assertFalse(pipeline.update(self.log.append))
        self.assertIn("not yet published", "\n".join(self.log))

    def test_update_returns_to_main_after_publishing(self):
        (self.work / "data/resolved.csv").write_text("a,b\n1,3\n")
        pipeline.publish(self.log.append, "review")
        self.assertTrue(pipeline.update(self.log.append))
        self.assertEqual(pipeline.branch(), "main")

    def stub_tests(self, ok=True):
        real = pipeline.test
        pipeline.test = lambda log: ok
        self.addCleanup(setattr, pipeline, "test", real)

    def test_publish_main_pushes_data_only_to_main(self):
        self.stub_tests()
        (self.work / "data/overrides.csv").write_text("row_id,decision\nx,accept\n")
        (self.work / "notes.txt").write_text("code change, not data\n")
        self.advance_origin()                                  # GitHub moved on meanwhile
        self.assertTrue(pipeline.publish_main(self.log.append), "\n".join(self.log))
        self.assertEqual(pipeline.branch(), "main")
        self.assertEqual(sh(self.work, "git", "rev-parse", "HEAD"), sh(self.work, "git", "rev-parse", "origin/main"))
        self.assertEqual(sh(self.work, "git", "show", "--name-only", "--format=", "HEAD").split(), ["data/overrides.csv"])
        self.assertIn("Review: ", sh(self.work, "git", "log", "-1", "--format=%s"))
        self.assertIn("notes.txt", sh(self.work, "git", "status", "--porcelain"), "code is never published this way")
        self.assertTrue((self.work / "new.txt").exists())

    def test_publish_main_folds_in_decisions_from_the_list_view(self):
        import csv as _csv
        import json as _json
        import resolve
        self.stub_tests()
        row = dict.fromkeys(resolve.OUT_FIELDS, "")
        row.update(row_id="IMG_1:shelf:1", status="weak")
        with open(self.work / "data/resolved.csv", "w", newline="") as f:
            w = _csv.DictWriter(f, fieldnames=resolve.OUT_FIELDS); w.writeheader(); w.writerow(row)
        sh(self.work, "git", "commit", "-qam", "resolved")
        sh(self.work, "git", "push", "-q")
        pick = _json.dumps({"source": "openlibrary", "work_id": "/works/W1", "title": "Wake"})
        with open(self.work / "data/overrides.csv", "w", newline="") as f:
            w = _csv.writer(f); w.writerow(["row_id", "decision", "pick_json", "note", "decided_at"])
            w.writerow(["IMG_1:shelf:1", "pick", pick, "", ""])
        self.assertTrue(pipeline.publish_main(self.log.append), "\n".join(self.log))
        got = next(_csv.DictReader(open(self.work / "data/resolved.csv")))
        self.assertEqual((got["status"], got["match_title"]), ("confirmed", "Wake"))

    def test_publish_main_with_nothing_new(self):
        self.stub_tests()
        self.assertTrue(pipeline.publish_main(self.log.append))
        self.assertIn("Nothing new to publish", "\n".join(self.log))

    def test_publish_main_stops_when_tests_fail(self):
        self.stub_tests(False)
        before = sh(self.work, "git", "rev-parse", "origin/main")
        (self.work / "data/resolved.csv").write_text("a,b\n5,5\n")
        self.assertFalse(pipeline.publish_main(self.log.append))
        self.assertEqual(sh(self.work, "git", "rev-parse", "origin/main"), before)
        self.assertIn("nothing was published", "\n".join(self.log))

    def test_publish_main_only_from_main(self):
        self.stub_tests()
        sh(self.work, "git", "checkout", "-q", "-b", "review-x")
        (self.work / "data/resolved.csv").write_text("a,b\n5,5\n")
        self.assertFalse(pipeline.publish_main(self.log.append))

    def test_backup_and_restore_carry_the_private_files_to_another_mac(self):
        import os, zipfile
        dl = self.tmp / "Downloads"
        dl.mkdir(exist_ok=True)
        os.environ["VB_DOWNLOADS"] = str(dl)
        self.addCleanup(os.environ.pop, "VB_DOWNLOADS", None)
        (self.work / "images/IMG_1__shelf__1").mkdir(parents=True)
        (self.work / "images/IMG_1__shelf__1/cover.jpg").write_bytes(b"\xff\xd8mine")
        (self.work / "images/IMG_1__shelf__1/meta.json").write_text("{}")
        (self.work / "data/reading.csv").write_text("title,status\nOutlive,reading\n")
        (self.work / "photos/jpg").mkdir(parents=True)
        (self.work / "photos/jpg/IMG_1.jpg").write_bytes(b"private photo")
        self.assertTrue(pipeline.backup(self.log.append, datetime(2026, 12, 11, 12, 30)))
        zpath = dl / "virtual-bookshelf-local-20261211-1230.zip"
        names = zipfile.ZipFile(zpath).namelist()
        self.assertIn("images/IMG_1__shelf__1/cover.jpg", names)
        self.assertIn("data/reading.csv", names)
        self.assertFalse(any(n.startswith("photos/") for n in names), "shelf photos come from Drive")
        # the new Mac: a fresh clone without the private files
        shutil.rmtree(self.work / "images")
        (self.work / "data/reading.csv").write_text("title,status\nNewer,reading\n")
        with zipfile.ZipFile(zpath, "a") as z:                 # a hostile entry is ignored
            z.writestr("../escape.txt", "no")
            z.writestr("scripts/evil.py", "no")
        self.assertTrue(pipeline.restore(self.log.append))
        self.assertEqual((self.work / "images/IMG_1__shelf__1/cover.jpg").read_bytes(), b"\xff\xd8mine")
        self.assertIn("Newer", (self.work / "data/reading.csv").read_text(), "files already here are kept")
        self.assertFalse((self.tmp / "escape.txt").exists())
        self.assertFalse((self.work / "scripts/evil.py").exists())

    def test_restore_says_what_to_do_without_a_backup(self):
        import os
        (self.tmp / "Empty").mkdir()
        os.environ["VB_DOWNLOADS"] = str(self.tmp / "Empty")
        self.addCleanup(os.environ.pop, "VB_DOWNLOADS", None)
        self.assertFalse(pipeline.restore(self.log.append))
        self.assertIn("pipeline.py backup", "\n".join(self.log))

    def test_branch_name(self):
        self.assertEqual(pipeline.review_branch_name(datetime(2026, 10, 31, 8, 5)), "review-20261031-0805")


if __name__ == "__main__":
    unittest.main()
