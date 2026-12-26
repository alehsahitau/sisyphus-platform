"""Детерминированный AnchorIndex и трёхблочная сводка сжатия."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from deepagents.backends import FilesystemBackend
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.agents.middlewares.anchor_index import (
    AnchorIndexExtractor,
    extract_anchor_index,
)
from src.agent_core.agents.middlewares.summarization import (
    DEFAULT_COMPACTION_SUMMARY_PROMPT,
    create_summarization_middleware,
    format_compaction_summary,
)
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from pathlib import Path

_UUID = '550e8400-e29b-41d4-a716-446655440000'
_UUID2 = '6ba7b810-9dad-11d1-80b4-00c04fd430c8'


def test_extract_anchor_index_collects_all_structural_categories() -> None:
    """UUID/сущности, VFS и S3 пути, URL, коды ошибок, даты и суммы извлекаются."""
    # Arrange
    text = (
        f'proposal_id={_UUID} goal_id: goal_7 trigger_id=trg_123 conversation_id: conv-9\n'
        'error_code: rate_limited tool_error quota_exceeded\n'
        'Файлы: /memory/MEMORY.md /skills/user/plan/SKILL.md /product-memory/PRODUCT.md '
        '/input/doc-1 /conversation_history/media/abc.png\n'
        'S3: users/u1/memory/rev_3/MEMORY.md\n'
        'Ссылка https://example.com/runs/42?x=1.\n'
        'Срок 2026-12-24 и 24.12.2026, зарплата от 150 000 до 250 000 руб., '
        'бюджет $120,000, лимит 8192 tokens и 15%.\n'
        f'Отдельный UUID {_UUID2}.'
    )

    # Act
    index = extract_anchor_index(text)
    rendered = index.render_block()
    values = {
        anchor.kind: {item.value for item in index.anchors if item.kind == anchor.kind} for anchor in index.anchors
    }

    # Assert
    assert f'proposal_id={_UUID}' in values['entity']
    assert 'goal_id=goal_7' in values['entity']
    assert 'trigger_id=trg_123' in values['entity']
    assert 'conversation_id=conv-9' in values['entity']
    assert _UUID2 in values['uuid']
    assert {
        '/memory/MEMORY.md',
        '/skills/user/plan/SKILL.md',
        '/product-memory/PRODUCT.md',
        '/input/doc-1',
        '/conversation_history/media/abc.png',
        'users/u1/memory/rev_3/MEMORY.md',
    } <= values['path']
    assert 'https://example.com/runs/42?x=1' in values['url']
    assert {'rate_limited', 'tool_error', 'quota_exceeded'} <= values['error_code']
    assert {'2026-12-24', '24.12.2026', '150 000 до 250 000 руб.', '$120,000', '8192 tokens', '15%'} <= values[
        'numeric'
    ]
    assert rendered.startswith('[ANCHOR_INDEX]\n- uuid: ' + _UUID2)
    assert '- entity: proposal_id=' in rendered
    assert '- path: /memory/MEMORY.md' in rendered


def test_extract_anchor_index_reads_json_style_entity_fields() -> None:
    """JSON-форма `"proposal_id": "..."` и `{"goal_id": ...}` даёт именованные якоря."""
    # Arrange
    text = '{"proposal_id": "6ba7b810-9dad-11d1-80b4-00c04fd430c8", "goal_id": "12"}'

    # Act
    rendered = extract_anchor_index(text).render_block()

    # Assert
    assert 'entity: proposal_id=6ba7b810-9dad-11d1-80b4-00c04fd430c8' in rendered
    assert 'entity: goal_id=12' in rendered


def test_anchor_index_is_deterministic_sorted_and_deduplicated() -> None:
    """Повторный порядок входа не меняет результат; дубли и варианты регистра сворачиваются."""
    # Arrange
    first = f'/memory/A.md {_UUID.upper()} https://example.com/a error_code: loop_detected /memory/A.md'
    second = f'error_code: LOOP_DETECTED https://example.com/a {_UUID} /memory/A.md'

    # Act
    left = extract_anchor_index(first)
    right = extract_anchor_index(second)
    index = left

    # Assert
    assert left == right
    assert [anchor.kind for anchor in index.anchors] == sorted(
        [anchor.kind for anchor in index.anchors],
        key=['uuid', 'entity', 'path', 'url', 'error_code', 'numeric'].index,
    )
    assert [anchor.value for anchor in index.anchors if anchor.kind == 'path'] == ['/memory/A.md']
    assert [anchor.value for anchor in index.anchors if anchor.kind == 'uuid'] == [_UUID]
    assert [anchor.value for anchor in index.anchors if anchor.kind == 'error_code'] == ['loop_detected']


def test_extract_anchor_index_limits_are_deterministic_and_marked_truncated() -> None:
    """Лимиты числа/длины/общего размера обрезают детерминированно и ставят признак."""
    # Arrange
    text = ' '.join(f'/memory/file_{index:03d}.md' for index in range(10))
    extractor = AnchorIndexExtractor(max_anchors=4, max_anchor_chars=20, max_total_chars=120)

    # Act
    first = extractor.extract(text)
    second = extractor.extract(text)

    # Assert
    assert first == second
    assert first.truncated is True
    assert first.total_found == 10
    assert len(first.anchors) <= 4
    assert all(len(anchor.value) <= 20 for anchor in first.anchors)
    assert len(first.render_block()) <= 120
    assert 'опущено якорей:' in first.render_block()
    assert first.anchors[0].value.startswith('/memory/file_')


@pytest.mark.parametrize(
    ('kwargs', 'message'),
    [
        ({'max_anchors': 0}, 'max_anchors'),
        ({'max_anchor_chars': 0}, 'max_anchor_chars'),
        ({'max_total_chars': 0}, 'max_total_chars'),
    ],
)
def test_anchor_index_limits_must_be_positive(kwargs: dict[str, int], message: str) -> None:
    """Нулевые/отрицательные лимиты отклоняются при сборке экстрактора."""
    with pytest.raises(ValueError, match=message):
        AnchorIndexExtractor(**kwargs)


def test_extract_anchor_index_reads_message_blocks_and_tool_calls() -> None:
    """Блочный контент сообщений и аргументы tool_calls тоже дают якоря."""
    # Arrange
    messages: list[Any] = [
        HumanMessage(content=[{'type': 'text', 'text': 'Посмотри /memory/MEMORY.md'}]),
        AIMessage(
            content='',
            tool_calls=[
                {
                    'name': 'read_document',
                    'args': {'document_id': _UUID, 'path': '/input/doc.pdf'},
                    'id': 'call-1',
                }
            ],
        ),
        ToolMessage(
            content=f'error_code: quota_exceeded https://example.com/profile/{_UUID2}',
            tool_call_id='call-1',
            name='read_document',
        ),
    ]

    # Act
    index = extract_anchor_index(messages)
    rendered = index.render_block()

    # Assert
    assert '/memory/MEMORY.md' in rendered
    assert '/input/doc.pdf' in rendered
    assert '/input/' in rendered
    assert f'uuid: {_UUID}' in rendered
    assert f'uuid: {_UUID2}' in rendered
    assert 'https://example.com/profile/' in rendered
    assert 'quota_exceeded' in rendered


def test_default_summary_prompt_keeps_required_sections_and_markers() -> None:
    """Дефолтный промпт сводки содержит разделы и контрактные маркеры deepagents."""
    prompt = DEFAULT_COMPACTION_SUMMARY_PROMPT

    for marker in ('## Цель', '## Решения', '## Открытые вопросы', '## Мутации', '<messages>', '{messages}'):
        assert marker in prompt
    assert '<media_reference_information>' in prompt


def test_format_compaction_summary_contains_three_blocks_and_honest_hint() -> None:
    """Итог состоит из ANCHOR_INDEX, SESSION_SUMMARY и честного RECOVERY_HINT."""
    # Arrange
    index = extract_anchor_index(f'proposal_id={_UUID} /memory/MEMORY.md')

    # Act
    text = format_compaction_summary(anchors=index, summary='  Цель: подготовить отчёт.  ')

    # Assert
    assert text.index('[ANCHOR_INDEX]') < text.index('[SESSION_SUMMARY]') < text.index('[RECOVERY_HINT]')
    assert f'proposal_id={_UUID}' in text
    assert 'Цель: подготовить отчёт.' in text
    assert 'session_search' in text
    assert 'не ищет по содержимому сообщений' in text
    assert 'conversation_id' not in text
    assert 'search by content' not in text


async def test_summarization_emits_anchor_index_verbatim_without_llm_rephrasing(tmp_path: Path) -> None:
    """LLM-сводка не перефразирует якоря: все якоря сжимаемой части в итоге дословно."""
    # Arrange
    summary_model = ToolSupportingFakeModel(
        messages=iter([AIMessage(content='LLM-сводка без якорей.')]),
        model_name='summary-probe',
    )
    agent_model = ToolSupportingFakeModel(messages=iter(()), model_name='agent-probe')
    middleware = create_summarization_middleware(
        summary_model,
        backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=True),
        trigger=('messages', 4),
        keep=('messages', 1),
        tail_mode='lean',
    )
    anchor_payload = (
        f'proposal_id={_UUID} /memory/MEMORY.md /input/doc.pdf '
        'https://example.com/runs/7 error_code: quota_exceeded 8192 tokens'
    )
    messages: list[Any] = [
        HumanMessage(content='Подготовь отклик.'),
        AIMessage(
            content='', tool_calls=[{'name': 'read_document', 'args': {'path': '/input/doc.pdf'}, 'id': 'call-1'}]
        ),
        ToolMessage(content=anchor_payload, tool_call_id='call-1', name='read_document'),
        HumanMessage(content='Учти лимит 8192 tokens.'),
        AIMessage(content='Готово.'),
    ]
    request = ModelRequest(model=agent_model, messages=messages, state={'messages': messages})
    seen_by_model: list[list[Any]] = []

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        seen_by_model.append(list(edited.messages))
        return ModelResponse(result=[AIMessage(content='Итог.')])

    # Act
    result = await middleware.awrap_model_call(request, handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert result.command is not None
    event = result.command.update['_summarization_event']
    summary_message = event['summary_message']
    content = str(summary_message.content)
    expected_anchors = extract_anchor_index(messages[:3])
    assert expected_anchors.anchors
    for anchor in expected_anchors.anchors:
        assert anchor.value in content
    assert '[ANCHOR_INDEX]' in content
    assert '[SESSION_SUMMARY]' in content
    assert 'LLM-сводка без якорей.' in content
    assert '[RECOVERY_HINT]' in content
    assert 'session_search' in content
    assert content.count('[ANCHOR_INDEX]') == 1
    assert event['file_path'] is not None
    assert seen_by_model
    assert any(
        isinstance(message, HumanMessage) and message.additional_kwargs.get('lc_source') == 'summarization'
        for message in seen_by_model[-1]
    )
