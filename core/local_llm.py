"""Local LLM bridge via Ollama for offline/fallback operation."""

import logging
import os
from abc import ABC, abstractmethod
from collections.abc import Generator
from typing import Any, Optional

from drift.core.config import DRIFT_LOCAL_MODEL, OLLAMA_HOST

# Lazy import so the module loads even when ollama is not installed
try:
    import ollama
except Exception:
    logging.getLogger(__name__).debug(
        "Operation failed; applying fallback", exc_info=True
    )
    ollama = None  # type: ignore[assignment]


class LocalLLMError(Exception):
    pass


class BaseLocalBridge(ABC):
    """Abstract Base Class for local inference bridges."""

    @abstractmethod
    def is_available(self) -> bool:
        pass

    @abstractmethod
    def list_models(self) -> list[str]:
        pass

    @abstractmethod
    def chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        system: str | None = None,
        stream: bool = False,
        temperature: float = 0.7,
    ) -> str:
        pass

    @abstractmethod
    def chat_stream(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        system: str | None = None,
        temperature: float = 0.7,
    ) -> Generator[str, None, None]:
        pass

    @abstractmethod
    def generate(
        self,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        stream: bool = False,
        temperature: float = 0.7,
        **kwargs: Any,
    ) -> str:
        pass

    @abstractmethod
    def generate_stream(
        self,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        temperature: float = 0.7,
        **kwargs: Any,
    ) -> Generator[str, None, None]:
        pass


class OllamaBridge(BaseLocalBridge):
    """Bridge to an Ollama server for local inference."""

    def __init__(self, host: str | None = None, model: str | None = None):
        self.host = host or OLLAMA_HOST
        self.model = model or DRIFT_LOCAL_MODEL
        self._client = None
        if ollama is not None:
            try:
                timeout = int(os.getenv("DRIFT_LOCAL_TIMEOUT", "300"))
                self._client = ollama.Client(host=self.host, timeout=timeout)
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )
                self._client = None

    def is_available(self) -> bool:
        if ollama is None or self._client is None:
            return False
        try:
            self._client.list()
            return True
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            return False

    def list_models(self) -> list[str]:
        if not self.is_available():
            return []
        try:
            assert self._client is not None
            resp = self._client.list()
            models = resp.get("models", [])
            return [m.get("model", m.get("name", "unknown")) for m in models]
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            raise LocalLLMError(f"Failed to list models: {exc}")

    @staticmethod
    def _build_options(
        temperature: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        env_temp = os.getenv("DRIFT_LOCAL_TEMPERATURE")
        if temperature is not None:
            resolved_temp = float(temperature)
        elif env_temp is not None and env_temp.strip() != "":
            resolved_temp = float(env_temp)
        else:
            resolved_temp = 0.7

        options: dict[str, Any] = {"temperature": resolved_temp}

        top_p = kwargs.get("top_p")
        if top_p is None:
            env_top_p = os.getenv("DRIFT_LOCAL_TOP_P")
            if env_top_p is not None and env_top_p.strip() != "":
                top_p = float(env_top_p)
        if top_p is not None:
            options["top_p"] = float(top_p)

        seed = kwargs.get("seed")
        if seed is None:
            env_seed = os.getenv("DRIFT_LOCAL_SEED")
            if env_seed is not None and env_seed.strip() != "":
                seed = int(env_seed)
        if seed is not None:
            options["seed"] = int(seed)

        num_ctx = kwargs.get("num_ctx")
        if num_ctx is None:
            env_ctx = os.getenv("DRIFT_LOCAL_NUM_CTX")
            if env_ctx is not None and env_ctx.strip() != "":
                num_ctx = int(env_ctx)
        if num_ctx is not None:
            options["num_ctx"] = int(num_ctx)

        num_thread = kwargs.get("num_thread")
        if num_thread is None:
            env_thread = os.getenv("DRIFT_LOCAL_NUM_THREAD")
            if env_thread is not None and env_thread.strip() != "":
                num_thread = int(env_thread)
        if num_thread is not None:
            options["num_thread"] = int(num_thread)

        env_predict = os.getenv("DRIFT_LOCAL_NUM_PREDICT")
        max_tok = kwargs.get("max_tokens") or kwargs.get("max_output_tokens")
        if env_predict is not None and env_predict.strip() != "":
            options["num_predict"] = int(env_predict)
        elif max_tok is not None:
            options["num_predict"] = int(max_tok)

        return options

    @staticmethod
    def _resolve_format(kwargs: dict[str, Any]) -> Any:
        fmt = kwargs.get("format")
        if fmt is None:
            env_fmt = os.getenv("DRIFT_LOCAL_FORMAT", "").strip()
            if env_fmt:
                fmt = env_fmt
        return fmt or None

    @staticmethod
    def _resolve_think(kwargs: dict[str, Any]) -> bool | str | None:
        think = kwargs.get("think")
        if think is None:
            env_think = os.getenv("DRIFT_LOCAL_THINK", "").strip().lower()
            if env_think in ("false", "0", "no"):
                return False
            if env_think in ("true", "1", "yes"):
                return True
            if env_think:
                return env_think
        return think

    def chat(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        system: str | None = None,
        stream: bool = False,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> str:
        """Synchronous chat completion."""
        if not self.is_available():
            raise LocalLLMError("Ollama is not available.")
        m = model or self.model
        try:
            assert self._client is not None
            fmt = self._resolve_format(kwargs)
            think = self._resolve_think(kwargs)
            call_kwargs: dict[str, Any] = {
                "model": m,
                "messages": messages,
                "stream": False,
                "options": self._build_options(temperature=temperature, **kwargs),
            }
            if fmt is not None:
                call_kwargs["format"] = fmt
            if think is not None:
                call_kwargs["think"] = think
            resp = self._client.chat(**call_kwargs)
            return resp["message"]["content"]
        except LocalLLMError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            raise LocalLLMError(f"Ollama chat failed: {exc}")

    def chat_stream(
        self,
        messages: list[dict[str, str]],
        model: str | None = None,
        system: str | None = None,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> Generator[str, None, None]:
        """Streaming chat completion."""
        if not self.is_available():
            raise LocalLLMError("Ollama is not available.")
        m = model or self.model
        try:
            assert self._client is not None
            stream = self._client.chat(
                model=m,
                messages=messages,
                stream=True,
                options=self._build_options(temperature=temperature, **kwargs),
            )
            for chunk in stream:
                text = chunk["message"]["content"]
                if text:
                    yield text
        except LocalLLMError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            raise LocalLLMError(f"Ollama stream failed: {exc}")

    def generate(
        self,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        stream: bool = False,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> str:
        """Raw generate (non-chat)."""
        if not self.is_available():
            raise LocalLLMError("Ollama is not available.")
        m = model or self.model
        try:
            assert self._client is not None
            options = self._build_options(temperature=temperature, **kwargs)
            fmt = self._resolve_format(kwargs)
            think = self._resolve_think(kwargs)
            call_kwargs: dict[str, Any] = {
                "model": m,
                "prompt": prompt,
                "system": system or "",
                "stream": False,
                "options": options,
            }
            if fmt is not None:
                call_kwargs["format"] = fmt
            if think is not None:
                call_kwargs["think"] = think
            resp = self._client.generate(**call_kwargs)
            return resp["response"]
        except LocalLLMError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            raise LocalLLMError(f"Ollama generate failed: {exc}")

    def generate_stream(
        self,
        prompt: str,
        model: str | None = None,
        system: str | None = None,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> Generator[str, None, None]:
        if not self.is_available():
            raise LocalLLMError("Ollama is not available.")
        m = model or self.model
        try:
            assert self._client is not None
            options = self._build_options(temperature=temperature, **kwargs)
            stream = self._client.generate(
                model=m,
                prompt=prompt,
                system=system or "",
                stream=True,
                options=options,
            )
            for chunk in stream:
                text = chunk.get("response", "")
                if text:
                    yield text
        except LocalLLMError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            raise LocalLLMError(f"Ollama generate stream failed: {exc}")


def health_check() -> dict[str, Any]:
    """Return health status for the local LLM stack."""
    bridge = OllamaBridge()
    ok = bridge.is_available()
    models = []
    if ok:
        try:
            models = bridge.list_models()
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
    return {
        "available": ok,
        "host": bridge.host,
        "default_model": bridge.model,
        "models": models,
        "client_installed": ollama is not None,
    }
