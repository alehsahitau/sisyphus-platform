"""Контракт support-агента: имя, изоляция и отсутствие глобальной критичности."""

from __future__ import annotations

from src.agent_core.registry.specs import DEFAULT_PRODUCT_SPECS, SUPPORT_ASSISTANT_SPEC
from src.application.support.constants import SUPPORT_AGENT_ID
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY


def test_support_id_matches_application_constant() -> None:
    """UI и bootstrap используют то же имя, что и спека ядра."""
    assert SUPPORT_ASSISTANT_SPEC.name == SUPPORT_AGENT_ID


def test_support_is_not_a_default_product_spec() -> None:
    """Агент не регистрируется безусловно: им управляет продуктовый флаг."""
    assert SUPPORT_ASSISTANT_SPEC not in DEFAULT_PRODUCT_SPECS
    assert SUPPORT_AGENT_ID not in {spec.name for spec in DEFAULT_PRODUCT_SPECS}


def test_support_bundle_is_read_only_and_minimal() -> None:
    """В bundle только справка и диагностика; критичность не расширяет его."""
    assert BUNDLES[SUPPORT_AGENT_ID] == ('search_product_docs', 'get_run_diagnostics')
    # Каталог знает цену сбоя этих read-инструментов, но required-набор агента
    # ограничен его bundle: `with_required_tools` не вливает чужие имена.
    assert TOOL_CRITICALITY['search_product_docs'] == 'required'
    assert TOOL_CRITICALITY['get_run_diagnostics'] == 'required'
    assert TOOL_CRITICALITY['propose_support_issue'] == 'side-effect'
