"""Единый helper identity модели: приоритет и устойчивость `_get_ls_params`."""

from __future__ import annotations

from typing import Any, cast

from langchain_core.messages import AIMessage

from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.middlewares._labels import model_label
from src.agent_core.agents.settings import AgentSpec
from src.agent_core.models.capabilities import model_identifier
from src.agent_core.models.identity import get_model_identifier, get_model_provider
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


class _Model:
    """Минимальный двойник для проверки приоритетов без реального SDK."""

    def __init__(
        self,
        *,
        model_name: Any = None,
        model: Any = None,
        ls_params: Any = None,
        raise_ls: bool = False,
    ) -> None:
        if model_name is not None:
            self.model_name = model_name
        if model is not None:
            self.model = model
        self._ls_params = ls_params
        self._raise_ls = raise_ls

    def _get_ls_params(self) -> Any:
        if self._raise_ls:
            raise RuntimeError('ls params broken')
        return self._ls_params


def test_identifier_priority_matches_pinned_deepagents_contract() -> None:
    """Приоритет `model_name` → `model` → `_get_ls_params` (как у pinned deepagents)."""
    both = _Model(model_name='from-name', model='from-model', ls_params={'ls_model_name': 'from-ls'})
    only_model = _Model(model='from-model', ls_params={'ls_model_name': 'from-ls'})
    only_ls = _Model(ls_params={'ls_model_name': 'from-ls'})
    empty_attrs = _Model(model_name='', model='', ls_params={'ls_model_name': 'from-ls'})

    assert get_model_identifier(both) == 'from-name'
    assert get_model_identifier(only_model) == 'from-model'
    assert get_model_identifier(only_ls) == 'from-ls'
    assert get_model_identifier(empty_attrs) == 'from-ls'
    assert model_identifier(cast('Any', _Model(model_name='from-name', model='from-model'))) == 'from-name'
    assert model_label(both) == 'from-name'


def test_provider_and_identifier_survive_ls_params_exception() -> None:
    """Исключение `_get_ls_params` не роняет сборку и не скрывает identity модели."""
    broken = _Model(model_name='safe-model', raise_ls=True)
    non_mapping = _Model(model_name='safe-model', ls_params=['not', 'a', 'mapping'])

    assert get_model_provider(broken) is None
    assert get_model_identifier(broken) == 'safe-model'
    assert get_model_provider(non_mapping) is None
    assert get_model_identifier(non_mapping) == 'safe-model'


async def test_factory_and_capabilities_use_same_identifier() -> None:
    """Метаданные handle и capability lookup видят один и тот же идентификатор."""
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]), model_name='from-model-name')
    object.__setattr__(model, 'model', 'from-model-attr')
    spec = AgentSpec(name='identity_probe', system_prompt='Ты тестовый агент.')

    handle = await build_agent(spec, model=model, tracing=False)

    assert get_model_identifier(model) == 'from-model-name'
    assert handle.model_name == 'from-model-name'
    assert handle.base_metadata['model'] == 'from-model-name'
    assert model_identifier(model) == 'from-model-name'
