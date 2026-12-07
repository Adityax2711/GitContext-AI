"""Regression tests for GitHub authentication and repository extraction fixes.

Covers: OAuth redirect to the UI, per-user token isolation, path allow-list,
optional login gate, placeholder env handling, token encryption, repo pagination.
"""

import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
from fastapi.testclient import TestClient

from gitcontext.auth import AuthService, decrypt_secret, encrypt_secret, env_value
from gitcontext.db import DatabaseManager
from gitcontext.github_service import GitHubService, GitHubServiceError
from gitcontext.server.app import app
from gitcontext.server.routes import _resolve_github_token, state


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    db = DatabaseManager(db_path=tmp_path / "hardening.db")
    state.db = db
    state.auth_service = AuthService(db=db)
    return TestClient(app)


def _login(client: TestClient, email: str) -> str:
    res = client.post("/api/auth/register", json={"email": email, "password": "SecretPass123"})
    assert res.status_code == 200, res.text
    return res.json()["token"] if "token" in res.json() else res.json()["auth_token"]


# --- 1. OAuth redirects back to the UI, token in the fragment -------------------------------
def test_oauth_callback_error_redirects_to_frontend_fragment(client: TestClient, monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "http://localhost:5173")
    res = client.get(
        "/api/auth/github/callback",
        params={"error": "access_denied", "error_description": "User cancelled"},
        follow_redirects=False,
    )
    assert res.status_code == 302
    location = res.headers["location"]
    assert location.startswith("http://localhost:5173/#")
    assert "auth_error=" in location
    assert "?" not in location.split("#")[0]  # nothing sensitive in the query string


# --- 2. Per-user GitHub token isolation -----------------------------------------------------
def test_github_token_is_per_user_never_shared(client: TestClient, monkeypatch):
    monkeypatch.delenv("GITCONTEXT_REQUIRE_AUTH", raising=False)
    svc = state.auth_service
    alice = svc.register_email_user("alice@example.com", "SecretPass123")
    bob = svc.register_email_user("bob@example.com", "SecretPass123")
    svc.link_github_to_user(alice["id"], {"id": 1, "login": "alice-gh"}, token="ghp_alice")
    sess_alice = svc.create_session(alice["id"])
    sess_bob = svc.create_session(bob["id"])

    # Even if a shared server token exists, Bob must never receive Alice's (or the shared) token
    state.github_service.set_token("ghp_shared_server_token")
    try:
        _, tok_alice = _resolve_github_token(f"Bearer {sess_alice}")
        _, tok_bob = _resolve_github_token(f"Bearer {sess_bob}")
    finally:
        state.github_service.set_token(None)

    assert tok_alice == "ghp_alice"
    assert tok_bob == ""


def test_repos_endpoint_requires_a_connected_github_account(client: TestClient):
    token = _login(client, "carol@example.com")
    res = client.get("/api/github/repos", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 401
    assert "GitHub" in res.json()["detail"]


# --- 3. Open server paths are blocked -------------------------------------------------------
def test_select_repository_rejects_arbitrary_server_paths(client: TestClient, tmp_path: Path):
    outside = tmp_path / "somewhere_else"
    outside.mkdir()
    res = client.post("/api/repository/select", json={"repository_path": str(outside), "reindex": False})
    assert res.status_code in (400, 403)

    res = client.post("/api/repository/select", json={"repository_path": "/etc", "reindex": False})
    assert res.status_code in (400, 403)


def test_select_repository_allows_configured_extra_root(client: TestClient, tmp_path: Path, monkeypatch):
    allowed = tmp_path / "my_projects" / "demo"
    allowed.mkdir(parents=True)
    (allowed / "main.py").write_text("print('hi')\n")
    monkeypatch.setenv("GITCONTEXT_ALLOWED_ROOTS", str(tmp_path / "my_projects"))
    res = client.post("/api/repository/select", json={"repository_path": str(allowed), "reindex": False})
    assert res.status_code == 200, res.text


# --- 4. Optional login gate -----------------------------------------------------------------
def test_login_gate_blocks_anonymous_when_enabled(client: TestClient, monkeypatch):
    monkeypatch.setenv("GITCONTEXT_REQUIRE_AUTH", "1")
    assert client.post("/api/chat", json={"message": "hi"}).status_code == 401
    assert client.get("/api/github/repos").status_code == 401


# --- 5. .env.example placeholders are treated as "not set" ----------------------------------
def test_placeholder_env_values_are_ignored(monkeypatch):
    monkeypatch.setenv("GITHUB_CLIENT_ID", "your_github_oauth_client_id_here")
    assert env_value("GITHUB_CLIENT_ID") == ""
    monkeypatch.setenv("GITHUB_CLIENT_ID", "Iv1.realclientid")
    assert env_value("GITHUB_CLIENT_ID") == "Iv1.realclientid"
    monkeypatch.setenv("GITHUB_TOKEN", "your_github_pat_here")
    assert GitHubService().token is None


# --- 6. Token encryption at rest ------------------------------------------------------------
def test_token_encryption_roundtrip(monkeypatch):
    fernet_mod = pytest.importorskip("cryptography.fernet")
    monkeypatch.setenv("GITCONTEXT_SECRET_KEY", fernet_mod.Fernet.generate_key().decode())
    stored = encrypt_secret("ghp_secret")
    assert stored.startswith("enc:") and "ghp_secret" not in stored
    assert decrypt_secret(stored) == "ghp_secret"
    assert decrypt_secret("ghp_legacy_plaintext") == "ghp_legacy_plaintext"  # old rows still work


# --- 7. Repo listing pages through ALL repos and reports errors -----------------------------
def _fake_page(start: int, count: int):
    items = [
        {
            "name": f"repo{i}",
            "full_name": f"me/repo{i}",
            "owner": {"login": "me"},
            "private": i % 2 == 0,
            "html_url": f"https://github.com/me/repo{i}",
            "clone_url": f"https://github.com/me/repo{i}.git",
        }
        for i in range(start, start + count)
    ]
    resp = MagicMock()
    resp.read.return_value = json.dumps(items).encode()
    resp.__enter__.return_value = resp
    return resp


def test_fetch_user_repositories_paginates():
    pages = [_fake_page(0, 100), _fake_page(100, 40), _fake_page(140, 0)]
    with patch("urllib.request.urlopen", side_effect=pages):
        repos = GitHubService(token="ghp_x").fetch_user_repositories(limit=300)
    assert len(repos) == 140  # more than the old 50/100 cap


def test_fetch_user_repositories_without_token_raises_401():
    with pytest.raises(GitHubServiceError) as exc:
        GitHubService(token="").fetch_user_repositories()
    assert exc.value.status_code == 401


# --- 8. Verified email & pre-auth takeover prevention ---------------------------------------
def test_fetch_github_email_ignores_unverified_emails():
    svc = AuthService()
    profile_resp = MagicMock()
    profile_resp.read.return_value = json.dumps({"id": 777, "login": "unverified-user", "email": None}).encode()
    profile_resp.__enter__.return_value = profile_resp

    emails_resp = MagicMock()
    emails_resp.read.return_value = json.dumps(
        [{"email": "victim@example.com", "primary": True, "verified": False}]
    ).encode()
    emails_resp.__enter__.return_value = emails_resp

    with patch("urllib.request.urlopen", side_effect=[profile_resp, emails_resp]):
        profile, email, err = svc.fetch_github_profile_and_email("ghp_dummy")

    assert err is None
    assert profile is not None
    assert email is None


def test_github_oauth_cannot_auto_takeover_existing_password_account(client: TestClient):
    svc = state.auth_service
    svc.register_email_user("victim@example.com", "VictimPass123")
    with pytest.raises(ValueError, match="already exists"):
        svc.login_or_create_github_user(
            {"id": 5555, "login": "attacker", "avatar_url": ""},
            token="ghp_attacker",
            email="victim@example.com",
        )


# --- 9. Set-password flow for OAuth users & disconnect --------------------------------------
def test_oauth_user_can_set_password_and_disconnect_github(client: TestClient):
    svc = state.auth_service
    oauth_user = svc.login_or_create_github_user(
        {"id": 4444, "login": "oauth_dev", "avatar_url": ""},
        token="ghp_oauth_dev",
        email=None,
    )
    assert oauth_user["has_password"] is False
    sess_token = svc.create_session(oauth_user["id"])
    headers = {"Authorization": f"Bearer {sess_token}"}

    # Cannot disconnect before setting email + password
    res_fail = client.post("/api/auth/github/disconnect", headers=headers)
    assert res_fail.status_code == 400

    # Set email + password via API
    res_set = client.post(
        "/api/auth/set-password",
        json={"email": "oauth_dev@example.com", "password": "NewStrongPassword1"},
        headers=headers,
    )
    assert res_set.status_code == 200, res_set.text
    assert res_set.json()["user"]["has_password"] is True
    assert res_set.json()["user"]["email"] == "oauth_dev@example.com"

    # Now disconnecting GitHub succeeds
    res_disc = client.post("/api/auth/github/disconnect", headers=headers)
    assert res_disc.status_code == 200
    assert res_disc.json()["user"]["github"]["connected"] is False


# --- 10. Auth gate protects repository read endpoints when enabled --------------------------
def test_login_gate_blocks_repo_read_endpoints_when_enabled(client: TestClient, monkeypatch):
    monkeypatch.setenv("GITCONTEXT_REQUIRE_AUTH", "1")
    assert client.get("/api/repository/tree").status_code == 401
    assert client.get("/api/repository/file", params={"file_path": "README.md"}).status_code == 401
    assert client.get("/api/search", params={"query": "test"}).status_code == 401
    assert client.get("/api/symbols").status_code == 401
    assert client.get("/api/patches").status_code == 401


# --- 11. Git clone strips embedded token from .git/config -----------------------------------
def test_clone_with_git_strips_token_from_remote(tmp_path: Path):
    svc = GitHubService(repos_dir=tmp_path)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        m = MagicMock()
        m.returncode = 0
        m.stderr = ""
        return m

    with patch("subprocess.run", side_effect=fake_run):
        ok, _ = svc._clone_with_git(
            "https://github.com/owner/private-repo.git",
            tmp_path / "dest",
            override_token="ghp_secret_tok",
        )

    assert ok is True
    assert len(calls) == 2
    assert "ghp_secret_tok@github.com" in calls[0][-2]
    assert calls[1] == [
        "git",
        "-C",
        str(tmp_path / "dest"),
        "remote",
        "set-url",
        "origin",
        "https://github.com/owner/private-repo.git",
    ]


# --- 12. Password validation & auth rate limiting -------------------------------------------
def test_auth_validation_and_rate_limit(client: TestClient):
    from gitcontext.server.routes import _rate_limit_buckets, _rate_limit_lock

    with pytest.raises(ValueError):
        state.auth_service.register_email_user("bad-email@", "ValidPass123")
    with pytest.raises(ValueError):
        state.auth_service.register_email_user("ok@example.com", "a" * 300)

    with _rate_limit_lock:
        _rate_limit_buckets.clear()
    try:
        for _ in range(20):
            res = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong"})
            assert res.status_code == 401
        res_limited = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong"})
        assert res_limited.status_code == 429
    finally:
        with _rate_limit_lock:
            _rate_limit_buckets.clear()
