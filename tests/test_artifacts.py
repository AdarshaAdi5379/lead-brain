"""Unit tests for the artifact storage abstraction (src/storage/artifacts.py)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.storage.artifacts import (
    ArtifactError,
    LocalArtifactStore,
    S3ArtifactStore,
    artifact_store_from_settings,
)


class _FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        self.objects[(Bucket, Key)] = {"body": bytes(Body), "content_type": ContentType}

    def generate_presigned_url(
        self, operation: str, *, Params: dict, ExpiresIn: int
    ) -> str:
        return (
            f"https://r2.example.com/{Params['Bucket']}/{Params['Key']}"
            f"?op={operation}&exp={ExpiresIn}"
        )

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self.objects.pop((Bucket, Key), None)

    def head_object(self, *, Bucket: str, Key: str) -> dict:
        if (Bucket, Key) not in self.objects:
            raise FileNotFoundError(Key)
        return {"ContentLength": len(self.objects[(Bucket, Key)]["body"])}


class LocalArtifactStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = LocalArtifactStore(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_save_exists_get_url_and_delete(self) -> None:
        uri = self.store.save_bytes(
            "screenshots/lead_1/home.png",
            b"png-bytes",
            content_type="image/png",
        )
        expected = self.root / "screenshots" / "lead_1" / "home.png"
        self.assertEqual(Path(uri), expected)
        self.assertTrue(expected.exists())
        self.assertEqual(expected.read_bytes(), b"png-bytes")
        self.assertTrue(self.store.exists("screenshots/lead_1/home.png"))
        self.assertEqual(self.store.get_url("screenshots/lead_1/home.png"), str(expected))

        self.assertTrue(self.store.delete("screenshots/lead_1/home.png"))
        self.assertFalse(self.store.exists("screenshots/lead_1/home.png"))
        self.assertFalse(self.store.delete("screenshots/lead_1/home.png"))

    def test_base_url_formats_http_url(self) -> None:
        store = LocalArtifactStore(self.root, base_url="http://localhost:8000/artifacts/")
        store.save_bytes("exports/run_1.csv", b"a,b\n")
        self.assertEqual(
            store.get_url("exports/run_1.csv"),
            "http://localhost:8000/artifacts/exports/run_1.csv",
        )

    def test_rejects_path_traversal_and_unsafe_keys(self) -> None:
        for bad_key in ("", "../escape.txt", "a/../../b", "/etc/passwd", "bad\x00key"):
            with self.assertRaises(ArtifactError, msg=f"expected rejection for {bad_key!r}"):
                self.store.save_bytes(bad_key, b"x")


class S3ArtifactStoreTest(unittest.TestCase):
    def test_save_get_url_exists_and_delete_with_prefix(self) -> None:
        client = _FakeS3Client()
        store = S3ArtifactStore(
            bucket="lead-assets",
            prefix="ws-1",
            client=client,
        )
        uri = store.save_bytes("exports/leads.csv", b"name\nAcme\n", content_type="text/csv")
        self.assertEqual(uri, "s3://lead-assets/ws-1/exports/leads.csv")
        self.assertTrue(store.exists("exports/leads.csv"))
        self.assertEqual(
            client.objects[("lead-assets", "ws-1/exports/leads.csv")]["content_type"],
            "text/csv",
        )

        url = store.get_url("exports/leads.csv", expires_in_s=900)
        self.assertIn("ws-1/exports/leads.csv", url)
        self.assertIn("exp=900", url)

        self.assertTrue(store.delete("exports/leads.csv"))
        self.assertFalse(store.exists("exports/leads.csv"))

    def test_rejects_unsafe_keys(self) -> None:
        store = S3ArtifactStore(bucket="b", client=_FakeS3Client())
        with self.assertRaises(ArtifactError):
            store.save_bytes("../secret.txt", b"x")


class ArtifactFactoryTest(unittest.TestCase):
    def test_defaults_to_local_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = SimpleNamespace(DATA_DIR=Path(tmp))
            store = artifact_store_from_settings(settings)
            self.assertIsInstance(store, LocalArtifactStore)


if __name__ == "__main__":
    unittest.main()
