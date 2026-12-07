"""Tests for FastAPI backend routes and endpoints."""

from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from gitcontext.server.app import app
from gitcontext.server.routes import state


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def synthetic_bug_repo_path() -> Path:
    return Path(__file__).parent.parent / "fixtures" / "synthetic_bug_repo"


def test_api_status(client: TestClient):
    response = client.get("/api/status")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert "active_repository" in data
    assert "llm" in data


def test_api_repositories(client: TestClient):
    response = client.get("/api/repositories")
    assert response.status_code == 200
    repos = response.json()
    assert isinstance(repos, list)
    assert len(repos) >= 1
    assert any(r.get("is_active") for r in repos)


def test_api_repository_tree(client: TestClient, synthetic_bug_repo_path: Path):
    state.select_repo(str(synthetic_bug_repo_path))
    response = client.get("/api/repository/tree")
    assert response.status_code == 200
    tree = response.json()
    assert isinstance(tree, list)
    names = {node["name"] for node in tree}
    assert "math_ops.py" in names


def test_api_read_file(client: TestClient, synthetic_bug_repo_path: Path):
    state.select_repo(str(synthetic_bug_repo_path))
    response = client.get("/api/repository/file?file_path=math_ops.py&start_line=1&end_line=10")
    assert response.status_code == 200
    data = response.json()
    assert data["file_path"] == "math_ops.py"
    assert data["start_line"] == 1
    assert data["end_line"] == 10
    assert "divide_numbers" in data["content"]
    assert len(data["lines"]) == 10


def test_api_read_file_path_traversal(client: TestClient):
    response = client.get("/api/repository/file?file_path=../../etc/passwd")
    assert response.status_code == 404 or response.status_code == 400


def test_api_search(client: TestClient, synthetic_bug_repo_path: Path):
    state.select_repo(str(synthetic_bug_repo_path))
    response = client.get("/api/search?query=divide_numbers&top_k=2")
    assert response.status_code == 200
    data = response.json()
    assert "matches" in data


def test_api_chat_and_investigate(client: TestClient, synthetic_bug_repo_path: Path):
    state.select_repo(str(synthetic_bug_repo_path))

    # Test Chat
    chat_resp = client.post("/api/chat", json={"message": "Investigate zero division in divide_numbers"})
    assert chat_resp.status_code == 200
    chat_data = chat_resp.json()
    assert "final_answer" in chat_data
    assert len(chat_data["steps"]) >= 1

    # Test Investigate endpoint
    inv_resp = client.post("/api/investigate", json={"query": "Investigate zero division in divide_numbers"})
    assert inv_resp.status_code == 200
    inv_data = inv_resp.json()
    assert "findings" in inv_data
    assert "proposed_patch" in inv_data


def test_api_patch_verify_apply_and_rollback(client: TestClient, tmp_path: Path, monkeypatch):
    root = tmp_path / "allowed"
    repo = root / "demo"
    (repo / "tests").mkdir(parents=True)
    target = repo / "app.py"
    target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "from app import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("GITCONTEXT_ALLOWED_ROOTS", str(root))
    orig_active = state.active_repo_path
    orig_ws = state.workspace_root
    state.workspace_root = tmp_path
    try:
        sel = client.post("/api/repository/select", json={"repository_path": str(repo), "reindex": False})
        assert sel.status_code == 200, sel.text

        proposal = state.registry.patch_manager.propose_patch(
            file_path="app.py",
            modified_content="def add(a, b):\n    return a + b\n",
            title="Fix addition",
        )

        ver = client.post("/api/patch/verify", json={"patch_id": proposal.patch_id})
        assert ver.status_code == 200, ver.text
        vdata = ver.json()
        assert vdata["all_passed"] is True
        assert vdata["passed_tests"] == 1
        assert vdata["failed_tests"] == 0

        app_res = client.post("/api/patch/apply", json={"patch_id": proposal.patch_id})
        assert app_res.status_code == 200
        assert "return a + b" in target.read_text(encoding="utf-8")

        rb_res = client.post("/api/patch/rollback", json={"patch_id": proposal.patch_id})
        assert rb_res.status_code == 200, rb_res.text
        assert rb_res.json()["status"] == "reverted"
        assert "return a - b" in target.read_text(encoding="utf-8")
    finally:
        state.workspace_root = orig_ws
        if orig_active.is_dir():
            state.select_repo(str(orig_active), reindex=False)


def test_api_select_repo_uses_isolated_indexes(client: TestClient, tmp_path: Path, monkeypatch):
    root = tmp_path / "repos_root"
    repo_a = root / "alpha"
    repo_b = root / "beta"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    (repo_a / "alpha_mod.py").write_text("def alpha_unique_fn():\n    return 1\n", encoding="utf-8")
    (repo_b / "beta_mod.py").write_text("def beta_unique_fn():\n    return 2\n", encoding="utf-8")

    monkeypatch.setenv("GITCONTEXT_ALLOWED_ROOTS", str(root))
    orig_active = state.active_repo_path
    orig_ws = state.workspace_root
    state.workspace_root = tmp_path
    try:
        assert client.post("/api/repository/select", json={"repository_path": str(repo_a), "reindex": False}).status_code == 200
        assert client.post("/api/repository/select", json={"repository_path": str(repo_b), "reindex": False}).status_code == 200

        res_b = client.get("/api/search", params={"query": "beta_unique_fn", "top_k": 3})
        assert res_b.status_code == 200
        matches_b = res_b.json().get("matches", [])
        assert any("beta_mod.py" in m["file_path"] for m in matches_b)

        res_a = client.get("/api/search", params={"query": "alpha_unique_fn", "top_k": 3})
        assert res_a.status_code == 200
        matches_a = res_a.json().get("matches", [])
        assert all("alpha_mod.py" not in m["file_path"] for m in matches_a)
    finally:
        state.workspace_root = orig_ws
        if orig_active.is_dir():
            state.select_repo(str(orig_active), reindex=False)


def test_api_unknown_route_returns_404(client: TestClient):
    res = client.get("/api/does-not-exist-endpoint")
    assert res.status_code == 404


def test_qdrant_recreates_collection_on_reindex():
    from gitcontext.models import CodeChunk
    from gitcontext.vector_store import QDRANT_AVAILABLE, QdrantVectorStore, compute_deterministic_embedding

    if not QDRANT_AVAILABLE:
        pytest.skip("qdrant-client not installed")

    store = QdrantVectorStore(in_memory=True, embed_fn=lambda texts: [compute_deterministic_embedding(t) for t in texts])
    c1 = CodeChunk.create("r1", "code", "a.py", "fn_a", "python", 1, 2, "def fn_a(): return 1")
    c2 = CodeChunk.create("r1", "code", "b.py", "fn_b", "python", 1, 2, "def fn_b(): return 2")
    assert store.index_chunks([c1, c2]) == 2

    c3 = CodeChunk.create("r2", "code", "c.py", "fn_c", "python", 1, 2, "def fn_c(): return 3")
    assert store.index_chunks([c3]) == 1

    hits = store.search("fn_b", top_k=5)
    assert all(h.chunk.file_path == "c.py" for h in hits)
