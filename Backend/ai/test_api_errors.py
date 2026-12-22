"""Offline checks. Run python manage.py test ai --settings=travus.validation_settings."""
import os
from pathlib import Path
from unittest.mock import patch

import httpx
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import include, path
from rest_framework.test import APISimpleTestCase

from .provider import build_client
from .tests import photo


ENV = {"OPENAI_API_KEY": "unit-test", "OPENAI_BASE_URL": "http://127.0.0.1:1/v1", "GMS_KEY": ""}
MARKER = "private-test-message"
with patch.dict(os.environ, ENV):
    urlpatterns = [path("ai/", include("ai.urls"))]


@override_settings(ROOT_URLCONF=__name__)
class ProviderTests(APISimpleTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        client = build_client()
        self.addCleanup(client.close)
        for name in ("chat_client", "audio_client"):
            self.enterContext(patch(f"ai.views.{name}", client))
        # Intercept HTTP below the SDK so its response parser and retry logic run.
        self.http = self.enterContext(patch.object(httpx.HTTPTransport, "handle_request"))
        self.provider = client

    def post(self, endpoint):
        if endpoint == "chat":
            return self.client.post("/ai/chat/", {"question": "어디인가요?"}, format="json")
        if endpoint == "spot-description":
            return self.client.post("/ai/spot-description/", {"spot_name": "공원"}, format="json")
        upload = (SimpleUploadedFile("test.jpg", photo(), "image/jpeg") if endpoint == "image"
                  else SimpleUploadedFile("test.webm", b"sample", "audio/webm"))
        key = "image" if endpoint == "image" else "audio"
        return self.client.post(f"/ai/{endpoint}/", {key: upload}, format="multipart")

    def check_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.data)
        self.assertEqual(set(response.data), {"error", "code"})
        self.assertEqual(response.data["code"], code)
        self.assertNotIn(MARKER.encode(), response.content)

    def test_status_code_and_type_not_free_text_determine_error(self):
        for status, extra, expected, code in (
            (429, {"code": "insufficient_quota"}, 429, "AI_QUOTA_EXCEEDED"),
            (429, {"type": "insufficient_quota"}, 429, "AI_QUOTA_EXCEEDED"),
            (429, {"code": "rate_limit_exceeded"}, 429, "AI_RATE_LIMITED"),
            (400, {"code": "insufficient_quota"}, 429, "AI_QUOTA_EXCEEDED"),
            (500, {"code": "server_error"}, 503, "AI_UNAVAILABLE"),
            (503, {}, 503, "AI_UNAVAILABLE"),
            (401, {}, 503, "AI_UNAVAILABLE"),
            (504, {}, 504, "AI_TIMEOUT"),
        ):
            with self.subTest(status=status, extra=extra):
                self.http.reset_mock()
                body = {"error": {"message": f"quota metrics {MARKER}", **extra}}
                self.http.return_value = httpx.Response(status, json=body)
                with self.assertLogs("ai.provider", "WARNING") as logs:
                    self.check_error(self.post("chat"), expected, code)
                self.assertNotIn(MARKER, str(logs.output))
                self.assertIn(code, str(logs.output))
                self.http.assert_called_once()

    def test_transport_failures_are_not_retried(self):
        for endpoint in ("image", "chat", "speech", "spot-description"):
            for exc, status, code in (
                (httpx.ConnectError, 503, "AI_UNAVAILABLE"),
                (httpx.ReadTimeout, 504, "AI_TIMEOUT"),
            ):
                with self.subTest(endpoint=endpoint, failure=exc):
                    self.http.reset_mock()
                    self.http.side_effect = exc(MARKER)
                    self.check_error(self.post(endpoint), status, code)
                    self.http.assert_called_once()
                    request = self.http.call_args.args[0]
                    self.assertEqual(request.extensions["timeout"], dict(connect=2, read=7, write=3, pool=1))

    def test_unusable_2xx(self):
        for endpoint, payload in (
            ("image", {"output": []}),
            ("image", {"output": None}),
            ("image", {"status": "incomplete", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "partial"}]}]}),
            ("chat", {"choices": []}),
            ("chat", {"choices": [{"message": {"content": None}}]}),
            ("chat", {"choices": [{"message": {"content": "  \n"}}]}),
            ("chat", {"choices": [{}]}),
            ("speech", {"text": "  "}),
            ("spot-description", {}),
        ):
            with self.subTest(endpoint=endpoint, payload=payload):
                self.http.return_value = httpx.Response(200, json=payload)
                self.check_error(self.post(endpoint), 502, "AI_INVALID_RESPONSE")
        for endpoint in ("chat", "speech", "image"):
            with self.subTest(non_json=endpoint):
                self.http.return_value = httpx.Response(200, text=MARKER)
                self.check_error(self.post(endpoint), 502, "AI_INVALID_RESPONSE")

    def test_preserve_success_keys(self):
        for endpoint, key in (("chat", "answer"), ("spot-description", "description"),
                              ("image", "result"), ("speech", "text")):
            payload = {"choices": [{"message": {"content": "공원"}}]}
            if endpoint == "image":
                payload = {"output": [{"type": "message", "content": [
                    {"type": "output_text", "text": "공원"}]}]}
            if endpoint == "speech":
                payload = {"text": "공원"}
            with self.subTest(endpoint=endpoint):
                self.http.return_value = httpx.Response(200, json=payload)
                response = self.post(endpoint)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {key: "공원"})

    def test_invalid_input_skips_provider(self):
        for data in ([1], {}, {"question": "   "}, {"question": 10},
                     {"question": "장소", "travel_name": []}):
            response = self.client.post("/ai/chat/", data, format="json")
            self.check_error(response, 400, "AI_INVALID_INPUT")
        for data, mime in ((b"", "audio/webm"), (b"x", "text/plain")):
            upload = SimpleUploadedFile("file.webm", data, mime)
            response = self.client.post("/ai/speech/", {"audio": upload}, format="multipart")
            self.check_error(response, 400, "AI_INVALID_INPUT")
        self.http.assert_not_called()

    def test_gateway_selection_and_missing_config(self):
        self.assertEqual(self.provider.base_url.host, "127.0.0.1")
        with patch.dict(os.environ, GMS_KEY="test", GMS_BASE_URL="http://localhost:1/v1"):
            with build_client() as gateway:
                self.assertEqual(gateway.base_url.host, "localhost")
                self.assertEqual(gateway.max_retries, 0)
        with patch.dict(os.environ, OPENAI_API_KEY=""), override_settings(OPENAI_API_KEY=""):
            self.assertIsNone(build_client())
        with patch("ai.views.chat_client", None), patch("ai.views.audio_client", None):
            for endpoint in ("image", "chat", "speech", "spot-description"):
                self.check_error(self.post(endpoint), 503, "AI_UNAVAILABLE")
            self.http.assert_not_called()

    def test_temp_file_removed_on_provider_timeout(self):
        from tempfile import NamedTemporaryFile
        paths = []

        def record_file(**kwargs):
            handle = NamedTemporaryFile(**kwargs)
            paths.append(Path(handle.name))
            return handle

        with patch("ai.views.NamedTemporaryFile", side_effect=record_file):
            self.http.side_effect = httpx.ReadTimeout(MARKER)
            self.check_error(self.post("speech"), 504, "AI_TIMEOUT")
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    def test_temp_file_failure_is_local(self):
        with patch("ai.views.NamedTemporaryFile", side_effect=OSError(MARKER)):
            self.check_error(self.post("speech"), 500, "AI_INTERNAL_ERROR")
        self.http.assert_not_called()
