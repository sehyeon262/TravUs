"""Run: python manage.py test api.test_sessions --settings=travus.auth_validation_settings"""
from datetime import timedelta
from secrets import token_urlsafe
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.urls import resolve
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from .views import LoginView, LogoutView, MeView


@skipUnless(apps.is_installed("rest_framework_simplejwt.token_blacklist"),
            "Use travus.auth_validation_settings for the session database")
class SessionTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = token_urlsafe(24)
        cls.user = get_user_model().objects.create_user(username="travus_test", password=cls.password)

    def login(self):
        response = self.client.post("/api/auth/login/", {
            "username": self.user.username, "password": self.password,
        }, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.data), {"access", "refresh", "user"})
        self.assertEqual(response.data["user"]["id"], self.user.pk)
        self.assertIn("no-store", response["Cache-Control"])
        return response.data

    def me(self, access):
        return self.client.get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {access}")

    def refresh(self, token):
        return self.client.post("/api/auth/refresh/", {"refresh": token}, format="json")

    def logout(self, access, token):
        return self.client.post("/api/auth/logout/", {"refresh": token}, format="json",
                                HTTP_AUTHORIZATION=f"Bearer {access}")

    def test_active_routes_and_lifetimes(self):
        for path, view in (("login", LoginView), ("logout", LogoutView), ("me", MeView)):
            self.assertIs(resolve(f"/api/auth/{path}/").func.cls, view)
        tokens = self.login()
        access, refresh = AccessToken(tokens["access"]), RefreshToken(tokens["refresh"])
        self.assertEqual(access["exp"] - access["iat"], 3600)
        self.assertEqual(refresh["exp"] - refresh["iat"], 14 * 86400)
        self.assertEqual(self.me(tokens["access"]).data["id"], self.user.pk)
        self.assertEqual(self.client.get("/api/auth/me/").status_code, 401)

    def test_expired_access_can_recover_with_valid_refresh(self):
        with patch.object(AccessToken, "lifetime", timedelta(seconds=-1)):
            tokens = self.login()
        self.assertEqual(self.me(tokens["access"]).status_code, 401)
        response = self.refresh(tokens["refresh"])
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(set(response.data), {"access"})
        self.assertEqual(self.me(response.data["access"]).data["id"], self.user.pk)
        # The project uses a fixed, non-rotating refresh token.
        self.assertEqual(self.refresh(tokens["refresh"]).status_code, 200)

    def test_refresh_rejects_expired_or_incomplete_input(self):
        with patch.object(RefreshToken, "lifetime", timedelta(seconds=-1)):
            tokens = self.login()
        for value, expected in ((tokens["refresh"], 401), (tokens["access"], 401), ("", 400)):
            response = self.refresh(value)
            self.assertEqual(response.status_code, expected)
            self.assertNotIn("access", response.data)
        self.assertEqual(self.client.post("/api/auth/refresh/", {}, format="json").status_code, 400)

    def test_inactive_user_cannot_refresh(self):
        tokens = self.login()
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(self.refresh(tokens["refresh"]).status_code, 401)

    def test_logout_blocks_only_the_submitted_refresh(self):
        first = self.login()
        second = self.login()
        response = self.logout(first["access"], first["refresh"])
        self.assertEqual(response.status_code, 205)
        self.assertEqual(response.content, b"")
        self.assertEqual(BlacklistedToken.objects.count(), 1)
        self.assertEqual(self.refresh(first["refresh"]).status_code, 401)
        self.assertEqual(self.refresh(second["refresh"]).status_code, 200)
        # Already issued access tokens expire independently.
        self.assertEqual(self.me(first["access"]).status_code, 200)

    def test_logout_requires_matching_authenticated_user(self):
        tokens = self.login()
        other = get_user_model().objects.create_user(username="second_test_user")
        second_refresh = str(RefreshToken.for_user(other))
        self.assertEqual(self.logout(tokens["access"], second_refresh).status_code, 403)
        self.assertFalse(BlacklistedToken.objects.exists())
        self.assertEqual(self.refresh(second_refresh).status_code, 200)

    def test_logout_validation_does_not_revoke_on_error(self):
        tokens = self.login()
        self.assertEqual(self.client.post("/api/auth/logout/", {}, format="json").status_code, 401)
        for value in (None, [], "", tokens["access"]):
            self.assertEqual(self.logout(tokens["access"], value).status_code, 400)
        self.assertFalse(BlacklistedToken.objects.exists())
        self.assertEqual(self.refresh(tokens["refresh"]).status_code, 200)
