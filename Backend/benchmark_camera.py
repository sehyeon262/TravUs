"""Compare the 648ac01 browser encoder and the current one against one local Django endpoint.

Run from Backend with Git history, Chrome, requirements.txt and playwright==1.66.1.
Uses only project assets. The AI response is simulated for both encoders.
python benchmark_camera.py --rounds 4 --kbps 1000 --output <new-result.json>
"""
import argparse
import base64
import json
import math
import os
import statistics
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from wsgiref.simple_server import WSGIRequestHandler, make_server

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "Frontend/travus/src"
BASELINE = "648ac01901de14739df0ff6dcc74deba3015cf24"


def original_encoder():
    source = subprocess.check_output(
        ["git", "-C", str(ROOT), "show", f"{BASELINE}:Frontend/travus/src/views/CameraView.vue"],
        encoding="utf-8",
    )
    start = source.index("const MAX_IMAGE_DIMENSION")
    end = source.index("const handleFocus", start)
    return source[start:end] + "export { resizeImageFile as preparePhoto }"


def local_app():
    os.environ.update(
        DJANGO_SETTINGS_MODULE="travus.validation_settings", TRAVUS_VALIDATION_DB=":memory:",
        OPENAI_API_KEY="offline-test", GMS_KEY="", OPENAI_BASE_URL="http://127.0.0.1:1/",
    )
    from django.core.wsgi import get_wsgi_application
    from django.conf import settings
    from django.urls import include, path

    application = get_wsgi_application()
    settings.ROOT_URLCONF = __name__
    global urlpatterns
    urlpatterns = [path("ai/", include("ai.urls"))]
    from ai.views import chat_client

    files = {
        "/": ("text/html", '<input type="file"><link rel="icon" href="data:,">'),
        "/old.js": ("text/javascript", original_encoder()),
        "/new.js": ("text/javascript", (FRONT / "utils/cameraImage.js").read_text(encoding="utf-8")),
    }

    def fake_response(**payload):
        data_url = payload["input"][0]["content"][1]["image_url"]
        header, encoded = data_url.split(",", 1)
        return SimpleNamespace(output_text=json.dumps({
            "mime": header[5:].split(";")[0],
            "payload": len(base64.b64decode(encoded, validate=True)),
            "base64": len(encoded),
        }))

    def dispatch(environ, start):
        route = environ["PATH_INFO"]
        if route in files:
            mime, data = files[route]
            start("200 OK", [("Content-Type", mime + "; charset=utf-8")])
            return [data.encode()]
        if route == "/ai/image/" and environ["REQUEST_METHOD"] == "POST":
            def with_length(status, headers, exc_info=None):
                headers.append(("X-Upload-Bytes", environ["CONTENT_LENGTH"]))
                return start(status, headers, exc_info)
            return application(environ, with_length)
        start("404 Not Found", [])
        return [b""]

    return dispatch, patch.object(chat_client.responses, "create", new=fake_response)


class QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):
        pass


MEASURE = """
async (version) => {
  const {preparePhoto} = await import('/' + version + '.js')
  const source = document.querySelector('input').files[0]
  const start = performance.now()
  const file = await preparePhoto(source)
  const data = new FormData()
  data.append('image', file)
  const encoded = performance.now()
  const response = await fetch('/ai/image/', {method:'POST',body:data})
  const result = JSON.parse((await response.json()).result)
  const done = performance.now()
  if (!response.ok || result.payload !== file.size || result.mime !== file.type) {
    throw Error('Unexpected upload response: ' + response.status)
  }
  return {version, photo:source.name, source:source.size, ...result,
          multipart:Number(response.headers.get('X-Upload-Bytes')),
          prepare_ms:encoded-start, request_ms:done-encoded, total_ms:done-start}
}
"""


def run(args):
    app, mock = local_app()
    photos = sorted((FRONT / "assets").glob("*.jpg"))
    if not photos:
        raise RuntimeError("Missing photo fixtures")
    rows = []
    with mock, make_server("127.0.0.1", 0, app, handler_class=QuietHandler) as server, sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True, args=[
            "--disable-background-networking", "--no-proxy-server",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            page = browser.new_page(service_workers="block")
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            page.set_input_files("input", str(photos[0]))
            for version in ("old", "new"):
                page.evaluate(MEASURE, version)
            if args.kbps:
                devtools = page.context.new_cdp_session(page)
                devtools.send("Network.enable")
                devtools.send("Network.emulateNetworkConditions", {
                    "offline": False, "latency": 0, "downloadThroughput": -1,
                    "uploadThroughput": args.kbps * 1000 / 8,
                })
            for repeat in range(args.rounds):
                for i, photo in enumerate(photos):
                    pair = ["old", "new"] if (repeat+i) % 2 == 0 else ["new", "old"]
                    for version in pair:
                        page.set_input_files("input", str(photo))
                        rows.append(dict(round=repeat+1, **page.evaluate(MEASURE, version)))
                print("round", repeat+1, "complete", flush=True)
            report = dict(browser=browser.version, kbps=args.kbps, rounds=args.rounds, rows=rows)
            with args.output.open("x", encoding="utf-8") as target:
                json.dump(report, target, indent=2)
        finally:
            browser.close()
            server.shutdown()
            thread.join()
    summarize(rows, args.rounds)


def summarize(rows, rounds):
    for version in ("old", "new"):
        subset = [r for r in rows if r["version"] == version]
        print(version, len(subset), "requests")
        for key in ("payload", "multipart", "base64"):
            unit = "characters" if key == "base64" else "bytes"
            print(key, unit, "per round", sum(r[key] for r in subset) / rounds)
        for key in ("prepare_ms", "request_ms", "total_ms"):
            values = sorted(r[key] for r in subset)
            p95 = values[math.ceil(len(values) * 0.95) - 1]
            print(key, "median", round(statistics.median(values), 2), "p95", round(p95, 2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--kbps", type=int, default=1000, help="Chrome upload cap, 0 for unthrottled")
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    if options.rounds < 1 or options.kbps < 0 or options.output.exists():
        parser.error("Invalid rounds, upload cap or output already exists")
    run(options)
