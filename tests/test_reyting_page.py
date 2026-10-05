"""The Uzbek invite leaderboard page and the optional home redirect."""

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import create_application


def test_reyting_page_is_served_in_uzbek():
    with TestClient(create_application()) as client:
        r = client.get("/reyting")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert '<html lang="uz">' in r.text
    assert "Takliflar reytingi" in r.text
    assert "/api/v1/referrals/leaderboard" in r.text


def test_home_redirects_only_when_configured(monkeypatch):
    monkeypatch.setattr(settings, "home_redirect", "/reyting")
    with TestClient(create_application()) as client:
        r = client.get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/reyting"

    monkeypatch.setattr(settings, "home_redirect", "")
    with TestClient(create_application()) as client:
        r = client.get("/", follow_redirects=False)
    assert r.status_code != 307
