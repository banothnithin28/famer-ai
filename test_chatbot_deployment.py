import atexit
import contextlib
import io
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


_TEMPORARY_DIRECTORY = tempfile.TemporaryDirectory(prefix="farmer-ai-chat-tests-")
_TEMPORARY_ROOT = Path(_TEMPORARY_DIRECTORY.name)
os.environ["DB_PATH"] = str(_TEMPORARY_ROOT / "farmer_chat_test.db")
os.environ["UPLOAD_FOLDER"] = str(_TEMPORARY_ROOT / "uploads")
os.environ["SECRET_KEY"] = secrets.token_urlsafe(32)
os.environ["DATABASE_URL"] = ""
os.environ["DATABASE_PROVIDER"] = "sqlite"
os.environ["REQUIRE_POSTGRES"] = "false"
os.environ["FLASK_ENV"] = "testing"
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

with contextlib.redirect_stdout(io.StringIO()):
    import app as app_module

app_module.app.config["TESTING"] = True


def _dispose_test_database():
    if app_module._database_engine is not None:
        app_module._database_engine.dispose()


atexit.register(_dispose_test_database)


class ChatbotDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        app_module._VERIFIED_GEMINI_MODEL = None

    def test_missing_api_key_returns_clear_503_error_instead_of_fake_reply(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}):
            app_module.gemini_client = None
            app_module._GEMINI_CLIENT_KEY = None

            for endpoint in ("/api/gemini/chat", "/api/chat"):
                with self.subTest(endpoint=endpoint):
                    res = self.client.post(
                        endpoint,
                        json={"message": "What is wrong with my tomato plant?", "language": "en"},
                    )
                    self.assertEqual(res.status_code, 503)
                    data = res.get_json()
                    self.assertFalse(data.get("success"))
                    self.assertIn("not configured", data.get("error", "").lower())
                    self.assertNotIn("reply", data)

    def test_upstream_gemini_failure_returns_clear_error_not_fallback(self):
        class FailingModels:
            def generate_content(self, **_kwargs):
                raise RuntimeError("503 UNAVAILABLE: model overloaded")

        failing_client = SimpleNamespace(models=FailingModels())
        with patch.object(app_module, "get_gemini_client", return_value=failing_client):
            res = self.client.post(
                "/api/gemini/chat",
                json={"message": "Should I water today?", "language": "en"},
            )
        self.assertEqual(res.status_code, 503)
        data = res.get_json()
        self.assertFalse(data.get("success"))
        self.assertTrue(data.get("error"))
        self.assertNotIn("reply", data)

    def test_rate_limit_error_from_gemini_returns_clear_message(self):
        class QuotaModels:
            def generate_content(self, **_kwargs):
                raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")

        quota_client = SimpleNamespace(models=QuotaModels())
        with patch.object(app_module, "get_gemini_client", return_value=quota_client):
            res = self.client.post(
                "/api/gemini/chat",
                json={"message": "Best fertilizer for cotton?", "language": "en"},
            )
        self.assertEqual(res.status_code, 503)
        data = res.get_json()
        self.assertFalse(data.get("success"))
        self.assertIn("rate limit", data.get("error", "").lower())

    def test_valid_gemini_response_returns_live_reply(self):
        class WorkingModels:
            def generate_content(self, **kwargs):
                return SimpleNamespace(
                    text=f"Live response from {kwargs['model']} for your cotton crop."
                )

        working_client = SimpleNamespace(models=WorkingModels())
        with patch.object(app_module, "get_gemini_client", return_value=working_client):
            res = self.client.post(
                "/api/gemini/chat",
                json={"message": "How do I manage cotton bollworm?", "language": "en"},
            )
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data.get("success"))
        self.assertIn("Live response from", data.get("reply", ""))
        self.assertTrue(str(data.get("powered_by", "")).startswith("gemini ("))

    def test_cors_and_health_endpoint_for_deployed_origins(self):
        health = self.client.get("/api/health")
        self.assertEqual(health.status_code, 200)
        health_data = health.get_json()
        self.assertEqual(health_data.get("status"), "ok")
        self.assertEqual(health_data["database"]["backend"], "sqlite")
        self.assertTrue(health_data["database"]["connected"])
        self.assertIn("ai_configured", health_data)
        self.assertIn("ai_model", health_data)

        preflight = self.client.options(
            "/api/gemini/chat",
            headers={"Origin": "https://farmer-ai.onrender.com"},
        )
        self.assertEqual(preflight.status_code, 204)
        self.assertEqual(
            preflight.headers.get("Access-Control-Allow-Origin"),
            "https://farmer-ai.onrender.com",
        )
        self.assertEqual(
            preflight.headers.get("Access-Control-Allow-Credentials"),
            "true",
        )

    def test_health_reports_postgresql_when_database_connection_succeeds(self):
        connection = SimpleNamespace(
            dialect_name="postgresql",
            execute=lambda _statement: None,
            close=lambda: None,
        )
        with (
            patch.object(
                app_module,
                "DATABASE_URL",
                "postgresql+pg8000://localhost/farmer_ai_test?sslmode=require",
            ),
            patch.object(app_module, "REQUIRE_POSTGRES", True),
            patch.dict(os.environ, {"DATABASE_PROVIDER": "render"}),
            patch.object(app_module, "get_db", return_value=connection),
        ):
            response = self.client.get("/api/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["database"],
            {"configured": True, "backend": "postgresql", "connected": True},
        )

    def test_health_rejects_non_postgresql_backend_when_postgres_is_required(self):
        connection = SimpleNamespace(
            dialect_name="sqlite",
            execute=lambda _statement: None,
            close=lambda: None,
        )
        with (
            patch.object(
                app_module,
                "DATABASE_URL",
                "postgresql+pg8000://localhost/farmer_ai_test",
            ),
            patch.object(app_module, "REQUIRE_POSTGRES", True),
            patch.dict(os.environ, {"DATABASE_PROVIDER": "render"}),
            patch.object(app_module, "get_db", return_value=connection),
        ):
            response = self.client.get("/api/health")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["database"],
            {"configured": True, "backend": "sqlite", "connected": True},
        )

    def test_health_returns_service_unavailable_when_database_connection_fails(self):
        from sqlalchemy.exc import SQLAlchemyError

        with self.assertLogs(app_module.app.logger, level="ERROR"):
            with patch.object(
                app_module, "get_db", side_effect=SQLAlchemyError("offline")
            ):
                response = self.client.get("/api/health")

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["database"]["connected"])
        self.assertNotIn("offline", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
