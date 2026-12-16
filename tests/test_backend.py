"""Tests for the auslex-ui backend API."""

import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

# Ensure the project root is on the path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import backend.api
from backend.app import app
from backend.secrets import get_key, load_secrets, set_key


@pytest.fixture(autouse=True)
def _clear_secrets(tmp_path):
    """Use a temp secrets dir and out_root for every test."""
    secrets_dir = tmp_path / "secrets"
    questions_dir = tmp_path / "questions"

    # Create minimal question set
    questions_dir.mkdir(parents=True)
    (questions_dir / "auslex.jsonl").write_text(
        '{"id":"q001","type":"mcq","priestley_area":"contract","jurisdiction":["Cth"],"difficulty":"pass","marks":10,"rubric":[{"criterion":"A","max":5},{"criterion":"B","max":5}],"canary":"x","version":"v1","question_text":"What is the law?","facts":null,"instructions":"Answer.","gold_answer":"A","required_authorities":[],"topics":[],"verification_hash":"abc","verification_note":""}'
    )

    with patch("backend.secrets.SECRETS_DIR", secrets_dir):
        with patch("backend.secrets.SECRETS_FILE", secrets_dir / "keys.json"):
            with patch("backend.api.OUTPUT_ROOT", tmp_path):
                with patch("backend.api.DEFAULT_QUESTIONS", questions_dir / "auslex.jsonl"):
                    # Rebuild run_manager with the temporary output root
                    from backend.api import run_manager as _orig_rm
                    from backend.run_state import RunManager

                    backend.api.run_manager = RunManager(output_root=tmp_path)
                    yield
                    # Restore original
                    backend.api.run_manager = _orig_rm


@pytest.fixture
def client():
    return TestClient(app)


class TestHealth:
    def test_health(self, client):
        r = client.get("/api/health")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "ok"


class TestSlots:
    def test_slots(self, client):
        r = client.get("/api/slots")
        assert r.status_code == 200
        slots = r.json()
        assert len(slots) == 8
        names = [s["name"] for s in slots]
        expected = {"gpt", "claude", "gemini", "groq", "deepseek", "mistral", "qwen", "local"}
        assert set(names) == expected


class TestQuestions:
    def test_questions_list(self, client):
        r = client.get("/api/questions")
        assert r.status_code == 200
        questions = r.json()
        assert isinstance(questions, list)
        assert len(questions) > 0

    def test_question_detail(self, client):
        r = client.get("/api/questions/q001")
        assert r.status_code == 200
        q = r.json()
        assert q["id"] == "q001"
        assert "question_text" in q


class TestKeys:
    def test_get_keys_no_keys(self, client):
        r = client.get("/api/keys")
        assert r.status_code == 200
        data = r.json()
        assert data["openai_key"] is None
        assert data["anthropic_key"] is None
        assert data["google_key"] is None
        assert data["local_base_url"] == "http://localhost:10000/v1"
        assert data["local_enable_thinking"] is False

    def test_set_keys(self, client, tmp_path):
        r = client.put(
            "/api/keys",
            json={
                "openai_key": "sk-test-123",
                "anthropic_key": "ant-test-123",
                "local_base_url": "http://localhost:9000/v1",
                "local_model": "my-model",
                "local_enable_thinking": True,
            },
        )
        assert r.status_code == 200
        assert r.json()["status"] == "ok"

        # Verify they were persisted (same patched dir as fixture).
        data = load_secrets()
        assert data["openai"] == "sk-test-123"
        assert data["anthropic"] == "ant-test-123"

    def test_test_connection_uses_the_providers_slot(self, client, monkeypatch):
        """The provider is "openai" but its slot is "gpt"; the match used to fail."""
        from auslex.runners import RawResponse

        asked = []

        class FakeRunner:
            def complete(self, messages, seed=None, item=None):
                return RawResponse(text="hello", model="gpt-test")

        def fake_get_runner(spec, allow_mock_fallback=False):
            asked.append(spec.name)
            return FakeRunner()

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setattr(backend.api, "get_runner", fake_get_runner)
        r = client.post("/api/keys/test/openai")
        assert r.status_code == 200
        assert r.json()["ok"] is True, r.json()
        assert asked == ["gpt"]

    def test_test_connection_reports_a_failed_call(self, client, monkeypatch):
        from auslex.runners import RawResponse

        class FailingRunner:
            def complete(self, messages, seed=None, item=None):
                return RawResponse(text="", error="HTTP 401: invalid x-api-key")

        monkeypatch.setenv("ANTHROPIC_API_KEY", "bad")
        monkeypatch.setattr(
            backend.api, "get_runner", lambda spec, allow_mock_fallback=False: FailingRunner()
        )
        data = client.post("/api/keys/test/anthropic").json()
        assert data["ok"] is False and "401" in data["detail"]

    def test_test_connection_unknown_provider(self, client):
        r = client.post("/api/keys/test/unknown")
        assert r.status_code == 200
        assert r.json()["ok"] is False


class TestRuns:
    def test_list_runs_empty(self, client):
        r = client.get("/api/runs")
        assert r.status_code == 200
        assert r.json() == []

    def test_create_run(self, client, tmp_path):
        r = client.post(
            "/api/runs",
            json={
                "models": ["gpt", "local"],
                "n_reps": 2,
                "base_seed": 42,
            },
        )
        assert r.status_code == 201
        data = r.json()
        assert "run_id" in data
        run_id = data["run_id"]

        # Wait for the background worker to finish, polling rather than sleeping.
        import time

        deadline = time.monotonic() + 30
        runs = client.get("/api/runs").json()
        while time.monotonic() < deadline and not (runs and runs[0].get("finished_at")):
            time.sleep(0.2)
            runs = client.get("/api/runs").json()
        assert len(runs) == 1
        assert runs[0]["run_id"] == run_id
        assert runs[0]["models"] == ["gpt", "local"]
        assert runs[0]["n_reps"] == 2

    def test_mock_only_run_uses_mocks_with_a_configured_key(self, client, monkeypatch):
        from threading import Event

        completed = Event()
        worker = backend.api.run_manager._run_worker

        def tracked_worker(cfg):
            try:
                worker(cfg)
            finally:
                completed.set()

        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        monkeypatch.setattr(backend.api.run_manager, "_run_worker", tracked_worker)

        def unexpected_live_runner(*args, **kwargs):
            raise AssertionError("mock-only mode selected a live runner")

        monkeypatch.setattr("auslex.run.orchestrator.get_runner", unexpected_live_runner)
        response = client.post(
            "/api/runs",
            json={"models": ["gpt"], "n_reps": 1, "mock_only": True},
        )
        assert response.status_code == 201
        assert completed.wait(timeout=5)
        run_id = response.json()["run_id"]
        status = client.get(f"/api/runs/{run_id}/status").json()
        assert status["status"] == "done"
        assert status["n_ok"] == 1
        assert status["models"][0]["is_mock"] is True

    def test_run_status(self, client, tmp_path):
        r = client.post("/api/runs", json={"models": ["gpt"], "n_reps": 1, "base_seed": 0})
        run_id = r.json()["run_id"]

        r2 = client.get(f"/api/runs/{run_id}/status")
        assert r2.status_code == 200
        status = r2.json()
        assert status["run_id"] == run_id
        assert status["status"] in ("pending", "running", "done", "error")

    def test_run_not_found(self, client):
        r = client.get("/api/runs/nonexistent/status")
        assert r.status_code == 404

    def test_item_results_not_found(self, client):
        r = client.get("/api/runs/nonexistent/item-results?model=gpt&question=q001")
        assert r.status_code == 404


class TestLocalProbe:
    def test_probe_local(self, client):
        r = client.get("/api/local/probe")
        assert r.status_code == 200
        data = r.json()
        assert "reachable" in data
        assert "models" in data


class TestExport:
    def test_export_site_not_found(self, client):
        r = client.post("/api/runs/nonexistent/export-site")
        assert r.status_code == 404

    def test_export_hf_not_found(self, client):
        r = client.post("/api/runs/nonexistent/export-hf")
        assert r.status_code == 404


class TestSecretsFunctions:
    def test_default_values(self, tmp_path):
        with patch("backend.secrets.SECRETS_DIR", tmp_path / "secrets"):
            data = load_secrets()
            assert data == {}

    def test_set_and_get(self, tmp_path):
        with patch("backend.secrets.SECRETS_DIR", tmp_path / "secrets"):
            set_key("openai", "sk-1")
            set_key("anthropic", "ant-1")
            assert get_key("openai") == "sk-1"
            assert get_key("anthropic") == "ant-1"
            assert get_key("google") is None

    def test_file_permissions(self, tmp_path):
        with patch("backend.secrets.SECRETS_DIR", tmp_path / "secrets"):
            set_key("openai", "sk-1")
            secrets_file = tmp_path / "secrets" / "keys.json"
            mode = secrets_file.stat().st_mode
            assert mode & 0o777 == 0o600


class TestWebClient:
    def test_root_serves_the_web_client(self, client):
        """Without a local frontend build, / serves the client shipped in the package."""
        r = client.get("/")
        assert r.status_code == 200
        assert "AusLawExam-Bench" in r.text
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', r.text)
        assert assets
        for asset in assets:
            assert client.get(asset).status_code == 200


class TestDefaultPaths:
    def test_defaults_resolve_inside_the_repo(self, monkeypatch):
        """The default question set and runs folder sit in this checkout, not above it."""
        from backend.config import get_config

        repo_root = Path(__file__).resolve().parents[1]
        assert backend.api.ROOT == repo_root

        monkeypatch.delenv("AUSLEX_QUESTIONS", raising=False)
        monkeypatch.delenv("AUSLEX_OUT_ROOT", raising=False)
        cfg = get_config()
        questions = repo_root / "data" / "questions" / "auslex.jsonl"
        assert Path(cfg["questions_path"]) == questions
        assert questions.exists()
        assert Path(cfg["out_root"]) == repo_root


class TestCLI:
    def test_cli_main(self):
        """Test that the CLI entrypoint can be imported."""
        from backend.cli import main

        assert callable(main)


class TestReport:
    def test_report_serves_the_precomputed_stats_when_current(self, client, tmp_path):
        import json as _json

        scores = tmp_path / "scores" / "r1"
        stats = tmp_path / "stats" / "r1"
        scores.mkdir(parents=True)
        stats.mkdir(parents=True)
        (scores / "scored.jsonl").write_text("")
        (stats / "stats.json").write_text(_json.dumps({"run_id": "r1", "from": "cache"}))
        r = client.get("/api/runs/r1/report")
        assert r.status_code == 200 and r.json()["from"] == "cache"
