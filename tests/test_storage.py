import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from werkzeug.datastructures import FileStorage

from app import create_app, db
from app.models import NotificationConfig
from app.storage import StorageUploadError, generate_result_image_presigned_url, upload_result_image, upload_telegram_animation


class _FakeS3Client:
    def __init__(self):
        self.calls = []

    def put_object(self, **kwargs):
        self.calls.append(kwargs)


class StorageUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test.db"
        self.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
        })

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.temp_dir.cleanup()

    def _seed_storage_config(self, allowed_formats="JPEG,PNG,WEBP,GIF,PDF"):
        db.session.add_all([
            NotificationConfig(key="storage_enabled", value="true"),
            NotificationConfig(key="storage_provider", value="aws"),
            NotificationConfig(key="storage_bucket", value="result-bucket"),
            NotificationConfig(key="storage_region", value="us-east-1"),
            NotificationConfig(key="storage_access_key_id", value="abc"),
            NotificationConfig(key="storage_secret_access_key", value="xyz"),
            NotificationConfig(key="storage_allowed_formats", value=allowed_formats),
        ])
        db.session.commit()

    def test_upload_result_image_accepts_pdf_and_sets_pdf_content_type(self):
        with self.app.app_context():
            db.create_all()
            self._seed_storage_config()

            fake_client = _FakeS3Client()
            file_storage = FileStorage(
                stream=io.BytesIO(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"),
                filename="coa.pdf",
                content_type="application/pdf",
            )

            with patch("app.storage._build_client", return_value=fake_client):
                object_key = upload_result_image(file_storage, "group-tests")

            self.assertTrue(object_key.endswith(".pdf"))
            self.assertEqual(len(fake_client.calls), 1)
            call = fake_client.calls[0]
            self.assertEqual(call["ContentType"], "application/pdf")
            self.assertEqual(call["Bucket"], "result-bucket")

    def test_signed_download_encodes_filename_without_changing_inline_preview(self):
        with self.app.app_context():
            db.create_all()
            self._seed_storage_config()
            key = "result-images/group-tests/coa.pdf"
            inline = generate_result_image_presigned_url(key)
            download = generate_result_image_presigned_url(key, download_name='R\u00e9sultat"\r\n.pdf')
            self.assertNotIn("response-content-disposition", parse_qs(urlsplit(inline).query))
            self.assertEqual(parse_qs(urlsplit(download).query)["response-content-disposition"], [
                "attachment; filename*=UTF-8''R%C3%A9sultat%22%0D%0A.pdf",
            ])

    def test_upload_result_image_rejects_invalid_pdf_payload(self):
        with self.app.app_context():
            db.create_all()
            self._seed_storage_config()

            file_storage = FileStorage(
                stream=io.BytesIO(b"not-a-real-pdf"),
                filename="coa.pdf",
                content_type="application/pdf",
            )

            with patch("app.storage._build_client", return_value=_FakeS3Client()):
                with self.assertRaises(StorageUploadError):
                    upload_result_image(file_storage, "public-results")

    def test_upload_result_image_accepts_pdf_when_legacy_allowed_formats_omit_pdf(self):
        with self.app.app_context():
            db.create_all()
            self._seed_storage_config(allowed_formats="JPEG,PNG,WEBP,GIF")

            fake_client = _FakeS3Client()
            file_storage = FileStorage(
                stream=io.BytesIO(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"),
                filename="legacy.pdf",
                content_type="application/pdf",
            )

            with patch("app.storage._build_client", return_value=fake_client):
                object_key = upload_result_image(file_storage, "public-results")

            self.assertTrue(object_key.endswith(".pdf"))
            self.assertEqual(len(fake_client.calls), 1)
            self.assertEqual(fake_client.calls[0]["ContentType"], "application/pdf")

    def test_upload_telegram_animation_accepts_real_gif(self):
        with self.app.app_context():
            db.create_all()
            self._seed_storage_config()

            fake_client = _FakeS3Client()
            file_storage = FileStorage(
                stream=io.BytesIO(b"GIF89a" + b"\x00" * 32),
                filename="groupbuy.gif",
            )

            with patch("app.storage._build_client", return_value=fake_client):
                object_key = upload_telegram_animation(file_storage, "bot-commands")

            self.assertTrue(object_key.endswith(".gif"))
            self.assertEqual(fake_client.calls[0]["ContentType"], "image/gif")

    def test_upload_telegram_animation_accepts_mp4_loop(self):
        with self.app.app_context():
            db.create_all()
            self._seed_storage_config()

            fake_client = _FakeS3Client()
            file_storage = FileStorage(
                stream=io.BytesIO(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32),
                filename="groupbuy.mp4",
            )

            with patch("app.storage._build_client", return_value=fake_client):
                object_key = upload_telegram_animation(file_storage, "bot-commands")

            self.assertTrue(object_key.endswith(".mp4"))
            self.assertEqual(fake_client.calls[0]["ContentType"], "video/mp4")

    def test_upload_telegram_animation_rejects_unrecognized_payload(self):
        with self.app.app_context():
            db.create_all()
            self._seed_storage_config()

            file_storage = FileStorage(
                stream=io.BytesIO(b"not-a-real-animation"),
                filename="groupbuy.bin",
            )

            with patch("app.storage._build_client", return_value=_FakeS3Client()):
                with self.assertRaises(StorageUploadError):
                    upload_telegram_animation(file_storage, "bot-commands")


if __name__ == "__main__":
    unittest.main()
