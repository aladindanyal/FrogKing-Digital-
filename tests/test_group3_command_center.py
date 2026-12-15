"""Tests for Group 3 Executive Command Center: Analytics Charts API & Ctrl+K Spotlight Search API."""

import pytest
from starlette.testclient import TestClient

from bot.web.admin import create_admin_app


def test_analytics_and_spotlight_require_admin_auth():
    app = create_admin_app()
    client = TestClient(app)
    assert client.get("/api/admin/analytics").status_code == 401
    assert client.get("/api/admin/spotlight?q=test").status_code == 401
