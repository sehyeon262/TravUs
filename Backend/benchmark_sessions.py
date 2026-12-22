"""Offline Chrome → Axios/Pinia → Django session contract check.

Run python Backend/benchmark_sessions.py <source root> <new.csv> from the
current checkout. The target may be an archive of an earlier revision.
npm ci in Frontend/travus, Python dependencies, Playwright and Chrome required.
No network server, real users, production settings or .env files are used.
"""
import argparse
import csv
import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


HERE = Path(__file__).resolve().parent
ORIGIN = "http://localhost:8000"
# Use the selected revision's real API methods and Pinia store. The harness
# reproduces the login view's state transition, without handling a password.
BUNDLE = r"""
const esbuild = require('esbuild')
const path = require('node:path')
const code = `
import { createPinia, setActivePinia } from 'pinia'
import api from './services/api.js'
import { useAuthStore } from './stores/auth.js'
setActivePinia(createPinia())
const store = useAuthStore()
window.runBatch = async function (size, logout) {
  const result = await fetch('/api/auth/login/', {method: 'POST'})
  if (result.status !== 200) throw Error('Test login failed')
  const data = await result.json()
  if (store.startSession) store.startSession(data, true)
  else {
    localStorage.setItem('access_token', data.access)
    localStorage.setItem('refresh_token', data.refresh)
    store.currentUser = data.user
    store.isLoggedIn = true
  }
  if (logout) {
    if (api.logout) await api.logout()
    else store.logout()
  }
  const calls = Array.from({length: size}, () => api.getCurrentUser())
  const responses = await Promise.allSettled(calls)
  return {
    restored: responses.filter(r => r.status === 'fulfilled' &&
      r.value.status === 200 && r.value.data.id === data.user.id).length,
    store_active: !!store.isLoggedIn,
    saved_pair: !!(localStorage.getItem('access_token') && localStorage.getItem('refresh_token'))
  }
}
`
const result = esbuild.buildSync({
  stdin:{contents:code, resolveDir:path.resolve(process.argv[1])},
  bundle:true, write:false, platform:'browser', format:'iife', logLevel:'silent',
  define:{'import.meta.env':'{}', 'process.env.NODE_ENV':'"production"'},
  nodePaths:[path.resolve('node_modules')]
})
process.stdout.write(result.outputFiles[0].contents)
"""


class LocalAPI:
    """Keep SQLite and Django's in-process requests on the same thread."""

    def __init__(self, source):
        sys.path.insert(0, str(source / "Backend"))
        import travus
        # Let the old checkout reuse the same isolated settings and URL order.
        travus.__path__.append(str(HERE / "travus"))
        os.environ["DJANGO_SETTINGS_MODULE"] = "travus.auth_validation_settings"
        import django
        django.setup()
        from api import views
        from django.conf import settings
        from django.contrib.auth import get_user_model
        from django.core.management import call_command
        from rest_framework.test import APIClient

        assert Path(views.__file__).samefile(source / "Backend/api/views.py")
        db = settings.DATABASES["default"]
        assert db["NAME"] == ":memory:" and db["ENGINE"] == "django.db.backends.sqlite3"
        call_command("migrate", verbosity=0, interactive=False)
        self.login = {"username": "local_session_test", "password": token_urlsafe(24)}
        get_user_model().objects.create_user(**self.login)
        self.client = APIClient()
        self.counts = Counter()

    def request(self, endpoint, method, header, body, scenario):
        from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

        url = f"/api/auth/{endpoint}/"
        if endpoint == "login":
            access = AccessToken.lifetime if scenario in ("normal", "logout") else timedelta(seconds=-1)
            refresh = timedelta(seconds=-1) if scenario == "both_expired" else RefreshToken.lifetime
            with patch.object(AccessToken, "lifetime", access), patch.object(RefreshToken, "lifetime", refresh):
                response = self.client.post(url, self.login, format="json")
        else:
            kwargs = {"HTTP_AUTHORIZATION": header} if header else {}
            if method == "GET":
                response = self.client.get(url, **kwargs)
            else:
                response = self.client.post(url, body, format="json", **kwargs)
        status = response.status_code
        self.counts[endpoint, status] += 1
        return status, response.content


def run_case(browser, bundle, pool, api, scenario, size, iteration):
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

    counts = api.counts
    counts.clear()
    start = pool.submit(BlacklistedToken.objects.count).result()

    def intercept(route):
        req = route.request
        url = urlsplit(req.url)
        if (url.scheme, url.netloc) != ("http", "localhost:8000"):
            return route.abort()
        if url.path == "/":
            return route.fulfill(status=200, content_type="text/html", body="<title>TravUs</title>")
        if url.path not in {"/api/auth/login/", "/api/auth/refresh/", "/api/auth/me/", "/api/auth/logout/"}:
            return route.abort()
        endpoint = url.path.split("/")[-2]
        status, content = pool.submit(
            api.request, endpoint, req.method, req.headers.get("authorization"),
            json.loads(req.post_data or "{}"), scenario,
        ).result()
        route.fulfill(status=status, content_type="application/json", body=content)

    with browser.new_context(service_workers="block") as context:
        context.route("**/*", intercept)
        page = context.new_page()
        page.goto(ORIGIN)
        page.add_script_tag(content=bundle)
        result = page.evaluate("n => window.runBatch(n, n === 0)", size)
    blocked = pool.submit(BlacklistedToken.objects.count).result() - start
    def calls(endpoint):
        return sum(n for (name, _), n in counts.items() if name == endpoint)
    assert counts["login", 200] == 1
    assert calls("me") == counts["me", 401] + counts["me", 200]
    assert result["restored"] == counts["me", 200] <= size
    return dict(scenario=scenario, batch=size, iteration=iteration, first_401=counts["me", 401],
                refresh_calls=calls("refresh"), refresh_200=counts["refresh", 200],
                refresh_401=counts["refresh", 401], me_200=result["restored"],
                logout_calls=calls("logout"), logout_205=counts["logout", 205],
                new_blacklist_rows=blocked, store_active=result["store_active"], saved_pair=result["saved_pair"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if args.output.exists() or args.rounds < 1:
        parser.error("Choose a new output path and positive round count")
    source = args.source.resolve(strict=True)
    bundle = subprocess.check_output(
        ["node", "-e", BUNDLE, str(source / "Frontend/travus/src")],
        cwd=HERE.parent / "Frontend/travus",
    ).decode()
    with ThreadPoolExecutor(max_workers=1) as pool, sync_playwright() as pw:
        api = pool.submit(LocalAPI, source).result()
        browser = pw.chromium.launch(channel="chrome", headless=True, args=[
            "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
        ])
        try:
            cases = [("normal", 5), ("expired", 1), ("expired", 5), ("expired", 10),
                     ("both_expired", 5), ("logout", 0), ("expired_logout", 0)]
            rows = [run_case(browser, bundle, pool, api, scenario, size, iteration)
                    for iteration in range(1, args.rounds + 1) for scenario, size in cases]
        finally:
            browser.close()
    with args.output.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} local batches recorded")


if __name__ == "__main__":
    main()
