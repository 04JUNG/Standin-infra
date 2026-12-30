import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch, call

import release


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.enterContext(patch.object(release, "ROOT", self.root))
        self.compose = self.enterContext(patch.object(release, "compose"))
        self.build = self.enterContext(patch.object(release, "build", side_effect=lambda s, *_: s + ":new"))
        self.start = self.enterContext(patch.object(release, "start"))
        self.source = self.root / "source.tar.gz"
        self.source.write_bytes(b"archive")
        self.config = self.root / "compose.json"
        self.original = {"services": {k: {
            "image": k + ":old", "environment": {"KEEP": "yes"},
            "volumes": ["persistent:/data"], "env_file": ["private.env"]
        } for k in ("postgres", "bff", "inference", "converter", "caddy")}}
        self.config.write_text(json.dumps(self.original))
        (self.root / "storage.env").write_text(
            "AWS_ENDPOINT_URL_S3=https://example.r2.cloudflarestorage.com\n"
            "AWS_ACCESS_KEY_ID=fixture\nAWS_SECRET_ACCESS_KEY=fixture\n")
        self.sha = "a" * 40

    def test_forced_command_never_accepts_service_override_or_shell(self):
        valid = f"deploy {self.sha} {'b' * 64}"
        self.assertEqual(release.parse("server", valid)[0], "deploy")
        for group, value in [("postgres", valid), ("bff", "bash"), ("server", valid + " bff"),
                             ("bff", valid + "\n"), ("bff", valid + " && echo extra")]:
            with self.assertRaises(ValueError):
                release.parse(group, value)

    def test_archive_checks_hash_paths_links_and_repository_recipes(self):
        for kind in ("ok", "missing", "link", "parent", "digest"):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w:gz") as tar:
                tar.addfile(tarfile.TarInfo("Dockerfile"))
                if kind != "missing":
                    tar.addfile(tarfile.TarInfo("Dockerfile.converter"))
                if kind in ("link", "parent"):
                    item = tarfile.TarInfo("../file" if kind == "parent" else "link")
                    if kind == "link":
                        item.type = tarfile.SYMTYPE
                        item.linkname = "/tmp"
                    tar.addfile(item)
            stream.seek(0)
            digest = hashlib.sha256(stream.getvalue()).hexdigest()
            args = (stream, self.root / kind, "" if kind == "digest" else digest, release.GROUPS["server"])
            if kind == "ok":
                release.receive(*args)
            else:
                with self.assertRaises(ValueError):
                    release.receive(*args)

    def test_no_implicit_storage_fallback(self):
        (self.root / "storage.env").write_text("AWS_ENDPOINT_URL_S3=https://example.invalid")
        with self.assertRaises(ValueError):
            release.release("bff", self.sha, self.source, True)
        self.build.assert_not_called()

    def test_dry_run_does_not_activate(self):
        release.release("server", self.sha, self.source, False)
        self.assertEqual(json.loads(self.config.read_bytes()), self.original)
        self.assertEqual(self.build.call_count, 2)
        self.start.assert_not_called()

    def test_only_selected_group_changes_and_secrets_stay_on_host(self):
        release.release("bff", self.sha, self.source, True)
        spec = self.original["services"]["bff"]
        spec["image"] = "bff:new"
        spec["environment"]["DEPLOYMENT_VERSION"] = self.sha
        self.assertEqual(json.loads(self.config.read_bytes()), self.original)
        self.start.assert_called_once_with("bff", self.config)
        self.assertEqual((self.root / "releases/bff.tar.gz").read_bytes(), b"archive")

    def test_health_check_failure_restores_both_services(self):
        self.start.side_effect = [RuntimeError("unhealthy"), None]
        before = self.config.read_bytes()
        with self.assertRaises(RuntimeError):
            release.release("server", self.sha, self.source, True)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.start.call_args_list, [call("server", self.config)] * 2)
        self.assertFalse((self.root / "releases/server.tar.gz").exists())

    def test_validation_error_keeps_original(self):
        self.compose.side_effect = RuntimeError("invalid config")
        with self.assertRaises(RuntimeError):
            release.release("bff", self.sha, self.source, True)
        self.start.assert_not_called()
        self.assertEqual(json.loads(self.config.read_bytes()), self.original)
        self.assertFalse((self.root / ".compose.next.json").exists())
