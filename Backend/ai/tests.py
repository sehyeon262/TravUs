"""Run from Backend with python manage.py test ai --settings=travus.validation_settings."""
import base64
from io import BytesIO
import os
from unittest.mock import Mock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import include, path
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from rest_framework.test import APISimpleTestCase

from .image_upload import MAX_IMAGE_BYTES, ImageUploadError, validated_image


with patch.dict(os.environ, {"OPENAI_API_KEY": "offline-test-only", "GMS_KEY": ""}):
    urlpatterns = [path("ai/", include("ai.urls"))]


def photo(fmt="JPEG", size=(48, 32), **options):
    output = BytesIO()
    Image.new("RGB", size, "blue").save(output, format=fmt, **options)
    return output.getvalue()


@override_settings(ROOT_URLCONF=__name__)
class ImageUploadTests(APISimpleTestCase):
    def setUp(self):
        self.create = self.enterContext(patch("ai.views.chat_client.responses.create"))
        self.create.return_value.output_text = "사진 설명"

    def upload(self, data):
        # 확장자와 브라우저가 보낸 MIME 대신 파일의 실제 형식을 사용해야 한다.
        file = SimpleUploadedFile("camera.jpg", data, content_type="image/jpeg")
        return self.client.post("/ai/image/", {"image": file}, format="multipart")

    def assert_rejected(self, data, expected):
        with patch("ai.views.base64") as encoder:
            response = self.upload(data)
        self.assertEqual(response.status_code, expected, response.data)
        self.assertTrue(response.data["error"])
        encoder.b64encode.assert_not_called()
        self.create.assert_not_called()

    def test_static_formats_preserve_bytes_and_use_actual_mime(self):
        for fmt, mime in [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")]:
            with self.subTest(fmt=fmt):
                raw = photo(fmt, size=(900, 600))
                self.create.reset_mock()
                response = self.upload(raw)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"result": "사진 설명"})
                self.create.assert_called_once()
                params = self.create.call_args.kwargs
                self.assertEqual(params["model"], "gpt-4.1-mini")
                item = params["input"][0]["content"][1]
                header, encoded = item["image_url"].split(",", 1)
                self.assertEqual(header, f"data:{mime};base64")
                self.assertEqual(base64.b64decode(encoded, validate=True), raw)

    def test_missing_or_empty(self):
        self.assertEqual(self.client.post("/ai/image/", {}, format="multipart").status_code, 400)
        self.assert_rejected(b"", 400)

    def test_oversize_is_rejected_before_read(self):
        upload = Mock(size=MAX_IMAGE_BYTES + 1)
        with self.assertRaises(ImageUploadError) as raised:
            validated_image(upload)
        self.assertEqual(raised.exception.status_code, 413)
        upload.read.assert_not_called()
        self.assert_rejected(b"x" * (MAX_IMAGE_BYTES + 1), 413)

    def test_exact_size_limit_applies_to_file_not_multipart_envelope(self):
        def padded_png(count):
            meta = PngInfo()
            meta.add_text("padding", "x" * count)
            return photo("PNG", size=(900, 900), pnginfo=meta)

        raw = padded_png(MAX_IMAGE_BYTES - len(padded_png(0)))
        self.assertEqual(len(raw), MAX_IMAGE_BYTES)
        self.assertEqual(self.upload(raw).status_code, 200)
        self.create.assert_called_once()

    def test_both_axes_checked_before_pixel_decode(self):
        for size in ((901, 32), (32, 901)):
            raw = photo(size=size)
            with self.subTest(size=size), patch("PIL.JpegImagePlugin.JpegImageFile.load") as load:
                self.assert_rejected(raw, 413)
                load.assert_not_called()

    def test_damaged_images_fail_before_encoding(self):
        for fmt in ("JPEG", "PNG", "WEBP"):
            with self.subTest(fmt=fmt):
                self.assert_rejected(photo(fmt)[:-16], 400)

    def test_unsupported_files_disguised_as_jpeg(self):
        self.assert_rejected(photo("GIF"), 415)
        self.assert_rejected(b"not an image", 415)

    def test_animated_images_are_rejected(self):
        for fmt in ("WEBP", "PNG"):
            with self.subTest(fmt=fmt):
                next_frame = Image.new("RGB", (48, 32), "green")
                animated = photo(fmt, save_all=True, append_images=[next_frame], duration=200)
                self.assert_rejected(animated, 415)

    def test_provider_errors_keep_existing_http_status(self):
        for reason, expected in (("insufficient_quota", 429), ("offline", 503)):
            with self.subTest(reason=reason):
                self.create.side_effect = RuntimeError(reason)
                self.assertEqual(self.upload(photo()).status_code, expected)
