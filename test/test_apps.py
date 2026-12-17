"""Exercise package transfer and ownership checks on a real Linux filesystem."""

import base64
import hashlib
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from zipfile import ZipFile

from app_installer.install import install
from custom_components.hippos_home_assistant_integration_manager.apps import _transfer
from custom_components.hippos_home_assistant_integration_manager.archive import read_packages
from custom_components.hippos_home_assistant_integration_manager.models import Installation, ManagerError

from fixtures import FIRST, SECOND, TOKEN, REPOSITORY_ID


def app_archive(version, settings="", extra=None):
    raw = BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("snapshot/repository.yaml", "name: Example")
        archive.writestr("snapshot/demo/config.yaml", (
            f"name: Example\nslug: demo\nversion: '{version}'\narch: [amd64]\n{settings}"
        ))
        archive.writestr("snapshot/demo/Dockerfile", "FROM scratch")
        if extra:
            archive.writestr(f"snapshot/demo/{extra}", "unused")
    return raw.getvalue()


class AppTransferTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.target = self.root / "demo"

    def send(self, revision=FIRST, previous=None, repo=REPOSITORY_ID, tamper=False):
        package = read_packages(app_archive(revision.version))["app.demo"]
        item = Installation(repo, revision.sha, revision.version, revision.version)
        raw = _transfer(package, item, previous)
        self.assertNotIn(TOKEN.encode(), raw)
        digest = hashlib.sha256(raw).hexdigest()
        if tamper:
            raw += b"modified"
        install(self.root, digest, BytesIO(base64.b64encode(raw) + b"\n.\n"))

    def test_install_replace_and_reject_wrong_repository_or_revision(self):
        self.send()
        config = self.target / "config.json"
        original = config.read_bytes()
        for previous, repo in ((None, REPOSITORY_ID), ("f" * 40, REPOSITORY_ID), (FIRST.sha, 99)):
            with self.assertRaises(ValueError):
                self.send(SECOND, previous, repo)
            self.assertEqual(config.read_bytes(), original)
        self.send(SECOND, FIRST.sha)
        self.assertEqual(json.loads(config.read_bytes())["version"], "1.1.0-bbbbbbbbbbbb")

    def test_digest_and_foreign_paths(self):
        with self.assertRaises(ValueError):
            self.send(tamper=True)
        self.assertFalse(self.target.exists())
        foreign = self.root / "foreign"
        foreign.mkdir()
        self.target.symlink_to(foreign, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.send()
        self.assertEqual(list(foreign.iterdir()), [])

    def test_archive_rejects_secondary_apps_traversal_and_aliases(self):
        for extra in ("../other", "inner/config.json", "other/Config.yaml", ".hippos-integration-manager.json"):
            with self.assertRaises(ManagerError):
                read_packages(app_archive("1.0.0", extra=extra))
        with self.assertRaises(ManagerError):
            read_packages(app_archive("1.0.0", "ports: &other {}\nmap: *other\n"))

    def test_permissions_include_new_flags_and_custom_profiles(self):
        archive = app_archive("1.0.0", "host_network: true\nfuture_access: api\n", "apparmor.txt")
        permissions = json.loads(read_packages(archive)["app.demo"].permissions)
        self.assertTrue(permissions["host_network"])
        self.assertEqual(permissions["future_access"], "api")
        self.assertIn("AppArmor profile SHA-256", permissions)
