"""Offline experiment. Run once per revision with a Backend path and a new CSV path.

Exercise the real Django views and synchronous OpenAI client. For the timeout
case only, shorten the client's read limit to 300 ms against a 1 s delay.
Preserve each version's retry policy, including the SDK's backoff delays.
No project settings, .env files, remote service or production data are used.
"""

import argparse
import csv
import io
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True

HOST = "127.0.0.1"
TEXT = "여행지 안내입니다."
READ_LIMIT = 0.30
DELAY = 1.0
ENDPOINTS = {
    "image": ("/v1/responses", "result"),
    "chat": ("/v1/chat/completions", "answer"),
    "speech": ("/v1/audio/transcriptions", "text"),
}


@dataclass(frozen=True)
class Case:
    name: str
    expected_status: int
    expected_code: str = ""
    upstream: int = 200
    upstream_code: str = ""
    message: str = ""


CASES = (
    Case("success", 200),
    Case("missing", 400),
    Case("rate", 429, "AI_RATE_LIMITED", 429, "rate_limit_exceeded", "Request limit reached"),
    Case("quota", 429, "AI_QUOTA_EXCEEDED", 429, "insufficient_quota", "Billing limit reached"),
    Case("unrelated_quota", 503, "AI_UNAVAILABLE", 500, "server_error", "Failure in quota metrics"),
    Case("unavailable", 503, "AI_UNAVAILABLE", 503, "service_unavailable", "Temporarily unavailable"),
    Case("blank", 502, "AI_INVALID_RESPONSE"),
    Case("timeout", 504, "AI_TIMEOUT"),
)


def isolate_environment(port):
    """Restrict this test process to the single local stub, even on misconfiguration."""
    def local_only(event, args):
        if event == "socket.getaddrinfo" and args[0] != HOST:
            raise RuntimeError("Test blocked a non-local lookup")
        if event == "socket.connect" and args[1] != (HOST, port):
            raise RuntimeError("Test blocked a non-local connection")

    sys.addaudithook(local_only)
    for name in list(os.environ):
        if name.upper().endswith("_PROXY") or name.upper().startswith(("OPENAI_", "GMS_", "AZURE_OPENAI_")):
            os.environ.pop(name)
    base_url = f"http://{HOST}:{port}/v1"
    os.environ.update(NO_PROXY="*", GMS_KEY="dummy-gms", OPENAI_API_KEY="dummy-openai",
                      GMS_BASE_URL=base_url, OPENAI_BASE_URL=base_url)
    os.environ.pop("DJANGO_SETTINGS_MODULE", None)


def setup(backend):
    global urlpatterns
    sys.path.insert(0, str(backend))
    import django
    from django.conf import settings
    from django.urls import include, path

    settings.configure(
        SECRET_KEY="offline-only", OPENAI_API_KEY="dummy-openai", DEBUG=False,
        INSTALLED_APPS=["django.contrib.auth", "django.contrib.contenttypes", "rest_framework", "ai"],
        ALLOWED_HOSTS=["testserver"], ROOT_URLCONF=__name__, MIDDLEWARE=[],
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        REST_FRAMEWORK={"DEFAULT_AUTHENTICATION_CLASSES": []},
    )
    django.setup()
    logging.disable(logging.CRITICAL)
    urlpatterns = [path("ai/", include("ai.urls"))]
    from ai import views
    from rest_framework.test import APIClient

    if not Path(views.__file__).samefile(backend / "ai" / "views.py"):
        raise RuntimeError("Wrong source directory")
    return APIClient(), views


def fixture(endpoint, case, marker):
    if case.upstream != 200:
        return {"error": {"message": f"{case.message} {marker}", "type": case.upstream_code,
                          "code": case.upstream_code, "param": None}}
    text = "  \n " if case.name == "blank" else TEXT
    if endpoint == "image":
        return {"status": "completed", "output": [{"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}]}]}
    if endpoint == "chat":
        return {"choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": text}}]}
    return {"text": text}


class LocalAI(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        # Snapshot the response before delaying it. A client timeout may allow
        # the next case to start before this handler has finished writing.
        endpoint, case, marker = self.server.active
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.paths.append(self.path)
        data = json.dumps(fixture(endpoint, case, marker)).encode()
        if case.name == "timeout":
            time.sleep(DELAY)
        try:
            self.send_response(case.upstream)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except ConnectionError:
            if case.name != "timeout":
                raise


def request_data(endpoint, png):
    from django.core.files.uploadedfile import SimpleUploadedFile

    if endpoint == "image":
        return {"image": SimpleUploadedFile("tiny.png", png, "image/png")}
    if endpoint == "speech":
        # Synthetic upload to exercise multipart forwarding, not a sound quality test.
        return {"audio": SimpleUploadedFile("tiny.webm", b"\x1aE\xdf\xa3synthetic", "audio/webm")}
    return {"question": "어떤 곳인가요?", "travel_name": "테스트 관광지"}


def measure(api, client, server, endpoint, case, png):
    import httpx

    path, field = ENDPOINTS[endpoint]
    marker = f"PRIVATE_TEST_{endpoint.upper()}_{case.upstream}_{case.upstream_code.upper()}"
    server.active = (endpoint, case, marker)
    server.paths = []
    payload = {} if case.name == "missing" else request_data(endpoint, png)
    original = client.timeout
    try:
        if case.name == "timeout":
            client.timeout = httpx.Timeout(original)
            client.timeout.read = READ_LIMIT
        response = api.post(f"/ai/{endpoint}/", payload, format="json" if endpoint == "chat" else "multipart")
    finally:
        client.timeout = original
    attempts = len(server.paths)
    retryable = case.upstream in (429, 500, 503) or case.name == "timeout"
    expected_attempts = 0 if case.name == "missing" else 1 + (client.max_retries if retryable else 0)
    if server.paths != [path] * expected_attempts:
        raise RuntimeError(f"{endpoint}/{case.name}: expected {expected_attempts} hits at {path}, saw {server.paths}")
    body = response.json()
    status = response.status_code
    code = body.get("code", "")
    leak = marker.encode() in response.content
    status_ok = status == case.expected_status
    code_ok = code == case.expected_code if case.expected_code else None
    success_ok = body.get(field) == TEXT if case.name == "success" else None
    return dict(
        scenario=case.name, endpoint=endpoint, expected_status=case.expected_status, status=status,
        expected_code=case.expected_code, code=code, expected_attempts=expected_attempts, attempts=attempts,
        leak=leak, success_match=success_ok, status_match=status_ok, code_match=code_ok,
        contract_match=status_ok and code_ok is not False and success_ok is not False and not leak,
        detail="detail" in body, quota_message="quota" in str(body.get("error", "")).lower(),
        blank_success=status == 200 and not str(body.get(field, "")).strip(),
    )


def run(backend):
    with ThreadingHTTPServer((HOST, 0), LocalAI) as server:
        isolate_environment(server.server_port)
        api, views = setup(backend)
        from PIL import Image

        data = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(data, "PNG")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            rows = []
            for endpoint in ENDPOINTS:
                client = views.audio_client if endpoint == "speech" else views.chat_client
                for case in CASES:
                    rows.append(measure(api, client, server, endpoint, case, data.getvalue()))
            return rows
        finally:
            server.shutdown()
            thread.join()
            for client in {views.chat_client, views.audio_client}:
                client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backend", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output file")
    results = run(args.backend.resolve(strict=True))
    with args.output.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=results[0].keys())
        writer.writeheader()
        writer.writerows(results)
    print(f"{len(results)} cases, {sum(r['status_match'] for r in results)} status matches, "
          f"{sum(r['contract_match'] for r in results)} contract matches, "
          f"{sum(r['attempts'] for r in results)} provider attempts, {sum(r['leak'] for r in results)} leaks")
