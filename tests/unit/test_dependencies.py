"""Smoke-проверка ключевых зависимостей стека."""

from __future__ import annotations

from pydantic import BaseModel


def test_updated_stack_imports_and_pydantic() -> None:
    """Проверить работоспособность ключевых зависимостей стека."""
    import deepagents  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    import httpx  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    import uvicorn  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from langchain.agents import create_agent  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    assert callable(deepagents.create_deep_agent)
    assert callable(create_agent)
    assert callable(httpx.AsyncClient)
    assert callable(uvicorn.Config)

    class SampleSchema(BaseModel):
        skill: str
        score: float

    row = SampleSchema.model_validate({'skill': 'python', 'score': 0.95})
    assert row.skill == 'python'
