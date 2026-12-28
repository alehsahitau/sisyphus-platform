"""Контракт поверхности контейнера для owner-scoped деталей citation."""

from __future__ import annotations

from src.application.citations import GetCitationDetailQuery
from tests.contract.test_clean_architecture_contracts import (
    _APP_CONTAINER_PATH,
    _app_container_annotations,
    _app_container_type_imports,
    _ui_container_annotation_allowed,
)
from tests.support.container import build_test_container


def test_citation_detail_query_is_application_container_surface() -> None:
    """Запрос деталей доступен UI как прикладная операция с типом из `src.application`."""
    source = _APP_CONTAINER_PATH.read_text(encoding='utf-8')
    annotations = _app_container_annotations(source)
    imports = _app_container_type_imports(source)
    annotation = annotations.get('get_citation_detail_query')
    assert annotation is not None
    assert _ui_container_annotation_allowed(annotation, imports)

    container = build_test_container()
    assert isinstance(container.get_citation_detail_query, GetCitationDetailQuery)
