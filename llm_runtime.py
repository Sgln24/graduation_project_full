"""Deployment-aware configuration for an OpenAI-compatible LLM backend."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable
from dotenv import load_dotenv

load_dotenv()


GROQ_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:8001/v1"
DEFAULT_LOCAL_MODEL = "openai/gpt-oss-20b"


@dataclass(frozen=True)
class LLMRuntime:
    mode: str
    label: str
    base_url: str
    api_key: str
    default_model: str

    @property
    def configured(self) -> bool:
        if self.mode == "local":
            return bool(self.base_url and self.default_model)
        return bool(self.api_key)


def deployment_mode() -> str:
    mode = os.getenv("AI_DEPLOYMENT_MODE", "groq").strip().lower()
    if mode not in {"groq", "local"}:
        raise RuntimeError(
            "AI_DEPLOYMENT_MODE must be either 'groq' or 'local'."
        )
    return mode


def runtime() -> LLMRuntime:
    mode = deployment_mode()
    if mode == "local":
        return LLMRuntime(
            mode=mode,
            label="Local vLLM",
            base_url=os.getenv("LOCAL_LLM_BASE_URL", DEFAULT_LOCAL_BASE_URL).strip(),
            api_key=os.getenv("LOCAL_LLM_API_KEY", "local").strip() or "local",
            default_model=os.getenv("LOCAL_LLM_MODEL", DEFAULT_LOCAL_MODEL).strip(),
        )
    return LLMRuntime(
        mode=mode,
        label="Groq",
        base_url=os.getenv("GROQ_BASE_URL", GROQ_BASE_URL).strip(),
        api_key=os.getenv("GROQ_API_KEY", "").strip(),
        default_model=os.getenv("GROQ_LLM_MODEL", "openai/gpt-oss-120b").strip(),
    )


def model_name(groq_variable: str, groq_default: str) -> str:
    active = runtime()
    if active.mode == "local":
        return active.default_model
    return os.getenv(groq_variable, groq_default).strip()


def model_chain(*models: str) -> tuple[str, ...]:
    active = runtime()
    if active.mode == "local":
        return (active.default_model,)
    return tuple(dict.fromkeys(model for model in models if model))


def create_client(openai_class):
    active = runtime()
    if not active.configured:
        if active.mode == "groq":
            raise RuntimeError(
                "Groq AI was selected, but GROQ_API_KEY is not configured."
            )
        raise RuntimeError(
            "Local AI requires LOCAL_LLM_BASE_URL and LOCAL_LLM_MODEL."
        )
    if openai_class is None:
        raise RuntimeError("AI requires the 'openai' package to be installed.")
    return openai_class(
        api_key=active.api_key,
        base_url=active.base_url,
        max_retries=0,
    )


def unavailable_message() -> str:
    active = runtime()
    if active.mode == "local":
        return (
            f"Local AI is configured for {active.base_url} with model "
            f"{active.default_model}, but it is unavailable. Check that the vLLM "
            "server is running."
        )
    return "Groq AI is not configured. Add GROQ_API_KEY and restart the server."


def provider_notice() -> str:
    active = runtime()
    if active.mode == "local":
        return (
            f"sent to the university vLLM server ({active.default_model})"
        )
    return "sent to Groq"


def redaction_variables() -> Iterable[str]:
    return (
        "GROQ_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "LOCAL_LLM_API_KEY",
    )
