"""Exercise real repository tools and signatures with a local release directory."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import publish


class Publisher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        home = Path(temp.name)
        cls.enterClassContext(patch.dict(os.environ, GNUPGHOME=str(home), GH_REPO="test/repo"))
        cls.key = "ci@example.invalid"
        publish.run("gpg", "--batch", "--passphrase", "", "--quick-generate-key",
                    cls.key, "ed25519", "sign", "1d")
        cls.keyring = home / "test.gpg"
        publish.run("gpg", "--batch", "--output", cls.keyring, "--export", cls.key)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / "release"
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.writes = []
        self.enterContext(patch.object(publish, "gh", self.github))

    def github(self, command, *args):
        if command == "api":
            if not self.remote.exists():
                return ""
            return json.dumps([{"name": p.name, "digest": "sha256:" + publish.sha256(p)}
                               for p in self.remote.iterdir()])
        self.assertEqual(command, "release")
        op, tag, *params = args
        self.assertEqual(tag, "repo")
        if op == "download":
            for name in params[3::2]:
                shutil.copy(self.remote / name, params[1])
            return
        self.writes.append(op)
        if op == "delete-asset":
            (self.remote / params[0]).unlink()
            return
        if op == "create":
            self.remote.mkdir()
        else:
            self.assertEqual(op, "upload")
        for path in params:
            if isinstance(path, Path):
                if (self.remote / path.name).exists():
                    self.assertIn("--clobber", params)
                    self.assertNotIn(".pkg.tar.", path.name)
                shutil.copy(path, self.remote)

    def package(self, name, version):
        target = f"{name}-{version}-any.pkg.tar.zst"
        (self.root / ".PKGINFO").write_text(
            f"pkgname = {name}\npkgver = {version}\narch = any\nsize = 5\n")
        (self.root / name).write_text("hello")
        publish.run("bsdtar", "--zstd", "-cf", self.artifacts / target,
                    "-C", self.root, ".PKGINFO", name)
        return target

    def sync(self, **wanted):
        self.writes.clear()
        with tempfile.TemporaryDirectory() as tmp:
            publish.publish(Path(tmp), wanted, self.artifacts, self.keyring, self.key, "test")
        for ext in ("db", "files"):
            index = self.remote / f"test.{ext}"
            publish.verify(self.keyring, index)
            self.assertEqual(index.read_bytes(), Path(f"{index}.tar.gz").read_bytes())
            self.assertEqual(publish.read_index(index), {
                name: (file, publish.sha256(self.remote / file)) for name, file in wanted.items()
            })

    def test_upgrade_removal_and_noop_leave_cached_bytes_valid(self):
        one = self.package("one", "1-1")
        two = self.package("two", "2-1")
        self.sync(one=one, two=two)
        cached = {name: (self.remote / name).read_bytes() for name in (one, one + ".sig")}
        # A stale job supplies different bytes with the same filename.
        (self.artifacts / one).write_bytes(b"different build")
        self.sync(one=one, two=two)
        self.assertEqual(self.writes, [])
        new = self.package("two", "2-2")
        self.sync(one=one, two=new)
        self.assertFalse((self.remote / two).exists())
        self.assertFalse((self.remote / (two + ".sig")).exists())
        self.sync(one=one)
        self.assertFalse((self.remote / new).exists())
        for filename, content in cached.items():
            self.assertEqual((self.remote / filename).read_bytes(), content)

    def test_recover_interrupted_index_upload(self):
        one = self.package("one", "1-1")
        self.sync(one=one)
        two = self.package("two", "1-1")
        publish.run("gpg", "--batch", "--detach-sign", "-u", self.key, self.artifacts / two)
        for suffix in ("", ".sig"):
            shutil.move(self.artifacts / (two + suffix), self.remote)
        (self.remote / "test.db.tar.gz.sig").unlink()
        self.sync(one=one, two=two)
        (self.remote / "test.files").unlink()
        self.sync(one=one, two=two)
        self.assertEqual(self.writes, ["upload"])

    def test_refuse_untrusted_indexes_or_changed_assets(self):
        one = self.package("one", "1-1")
        self.sync(one=one)
        (self.remote / one).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "mismatched"):
            self.sync(one=one)
        self.assertEqual(self.writes, [])
        for name in ("test.db.sig", "test.db.tar.gz.sig"):
            (self.remote / name).write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "signed repository"):
            self.sync(one=one)
        self.assertEqual(self.writes, [])

    def test_missing_artifact_cannot_remove_a_package(self):
        one = self.package("one", "1-1")
        self.sync(one=one)
        with self.assertRaisesRegex(ValueError, "No built"):
            self.sync(two="two-1-1-any.pkg.tar.zst")
        self.assertEqual(self.writes, [])
        self.assertTrue((self.remote / one).exists())

    def test_stale_run_cannot_write(self):
        with patch.dict(os.environ, GITHUB_SHA="old"), patch.object(publish, "gh", return_value="new"):
            publish.main()

    def test_real_makepkg_targets(self):
        for name, version in (("app", "1.0"), ("app-git", "1.r2.g1234567")):
            recipe = self.root / name
            recipe.mkdir()
            (recipe / "PKGBUILD").write_text(
                f"pkgname={name}\npkgver=1.0\npkgrel=3\narch=(any)\n"
                f"pkgver() {{ echo {version}; }}\npackage() {{ :; }}\n")
            filename = subprocess.check_output([Path(__file__).with_name("target").resolve()],
                                               cwd=recipe, text=True).strip()
            self.assertEqual(filename, f"{name}-{version}-3-any.pkg.tar.zst")
            (self.artifacts / f"{name}.target").write_text(filename)
            self.assertEqual(publish.targets(self.root, self.artifacts)[name], filename)
