"""Port implemented by structured local language-model providers."""

from __future__ import annotations

from typing import Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel

StructuredModel = TypeVar("StructuredModel", bound=BaseModel)


class StructuredLLM(Protocol):
    def generate_structured(
        self,
        *,
        prompt: str,
        response_model: type[StructuredModel],
        model: str | None = None,
    ) -> StructuredModel:
        """Generate and validate one structured response."""
        ...


@runtime_checkable
class SQLTextLLM(Protocol):
    def generate_sql_text(
        self, *, prompt: str, model: str | None = None, think: bool | None = None
    ) -> str:
        """Return a bounded response using the installed local model's native template."""
        ...


@runtime_checkable
class SamplingSQLTextLLM(SQLTextLLM, Protocol):
    def generate_sql_text(
        self,
        *,
        prompt: str,
        model: str | None = None,
        think: bool | None = None,
        temperature: float | None = None,
        seed: int | None = None,
        keep_alive: int | str | None = None,
    ) -> str:
        """Return a bounded response with optional sampling and keep-alive controls."""
        ...


def call_sql_text(
    provider: SQLTextLLM,
    *,
    prompt: str,
    model: str | None = None,
    think: bool | None = None,
    temperature: float | None = None,
    seed: int | None = None,
    keep_alive: int | str | None = None,
) -> str:
    """Invoke ``generate_sql_text`` while preserving compatibility with minimal providers."""
    if temperature is not None or seed is not None or keep_alive is not None:
        import inspect

        params = inspect.signature(provider.generate_sql_text).parameters
        kwargs: dict[str, object] = {"prompt": prompt, "model": model, "think": think}
        if "temperature" in params and temperature is not None:
            kwargs["temperature"] = temperature
        if "seed" in params and seed is not None:
            kwargs["seed"] = seed
        if "keep_alive" in params and keep_alive is not None:
            kwargs["keep_alive"] = keep_alive
        return provider.generate_sql_text(**kwargs)  # type: ignore[arg-type]
    return provider.generate_sql_text(prompt=prompt, model=model, think=think)


def unload_provider_model(provider: object, *, model: str | None = None) -> None:
    """Explicitly unload the resident model at the end of a multi-turn case if supported."""
    unload = getattr(provider, "unload_model", None)
    if callable(unload):
        unload(model=model)
