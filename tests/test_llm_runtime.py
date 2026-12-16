import os
import unittest
from unittest import mock

from llm_runtime import create_client, deployment_mode, model_name, runtime
from cloud_transcribe import provider_api_key


class FakeOpenAI:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class LLMRuntimeTests(unittest.TestCase):
    def test_defaults_to_groq_without_changing_existing_deployments(self):
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "groq-secret"}, clear=True):
            self.assertEqual(deployment_mode(), "groq")
            self.assertEqual(runtime().base_url, "https://api.groq.com/openai/v1")
            self.assertEqual(
                model_name("TUTOR_GROQ_MODEL", "openai/gpt-oss-20b"),
                "openai/gpt-oss-20b",
            )

    def test_local_mode_uses_vllm_endpoint_and_one_model(self):
        environment = {
            "AI_DEPLOYMENT_MODE": "local",
            "LOCAL_LLM_BASE_URL": "http://university-vllm:8001/v1",
            "LOCAL_LLM_MODEL": "openai/gpt-oss-20b",
            "LOCAL_LLM_API_KEY": "server-secret",
            "GROQ_LLM_MODEL": "ignored-groq-model",
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            client = create_client(FakeOpenAI)
            self.assertEqual(client.kwargs["base_url"], environment["LOCAL_LLM_BASE_URL"])
            self.assertEqual(client.kwargs["api_key"], "server-secret")
            self.assertEqual(
                model_name("GROQ_LLM_MODEL", "openai/gpt-oss-120b"),
                "openai/gpt-oss-20b",
            )

    def test_invalid_deployment_mode_is_reported(self):
        with mock.patch.dict(
            os.environ, {"AI_DEPLOYMENT_MODE": "unknown"}, clear=True
        ):
            with self.assertRaisesRegex(RuntimeError, "AI_DEPLOYMENT_MODE"):
                runtime()

    def test_local_mode_disables_groq_transcription_even_if_a_key_exists(self):
        with mock.patch.dict(
            os.environ,
            {"AI_DEPLOYMENT_MODE": "local", "GROQ_API_KEY": "stale-key"},
            clear=True,
        ):
            self.assertIsNone(provider_api_key("groq"))


if __name__ == "__main__":
    unittest.main()
