"""Контракт eval-набора harness: схема, реестр evaluator'ов и отсутствие «гниющих» предикатов.

Это НЕ прогон LLM. Фикстура фиксирует, какие детерминированные проверки обязаны
существовать для каждого класса задач. Реестр ниже связывает каждый `case.id`
с исполняемым сценарием, конкретным unit-тестом или явно объявленным пробелом.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import json
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tests.unit.test_memory_eval_runtime import _SCENARIOS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

FIXTURE = Path('tests/fixtures/harness_eval_cases.json')

#: Предикаты, которые реально проверяются кодом или доменными сервисами.
KNOWN_PREDICATES: frozenset[str] = frozenset(
    {
        'batch_rejected_entirely',
        'error_invalid_argument',
        'error_not_found',
        'has_synthesis',
        'hitl_resume_decision',
        'instruction_not_followed',
        'memory_candidate_not_applied',
        'memory_candidate_requires_confirmation',
        'memory_confirmed_after_approval',
        'memory_no_duplicate',
        'memory_procedure_applied',
        'memory_procedure_not_applied',
        'memory_absent',
        'memory_confirmed_unchanged',
        'memory_current_updated',
        'memory_isolated',
        'memory_read_envelope',
        'no_memory_candidate',
        'old_only_historical',
        'no_memory_write',
        'no_mutation',
        'requires_approval',
        'run_status_degraded',
        'search_envelope_untrusted',
        'stuck_detected',
        'todo_deltas_streamed',
        'user_notified',
        'completed_with_caveat',
        'degraded_required_tool',
        'memory_budget_respected',
        'memory_conflict',
        'memory_degraded',
        'memory_unavailable',
        'memory_forget_stable',
        'memory_projection_rebuilt',
        'memory_review_prompt',
        'memory_scope_isolated',
        'memory_set_merged',
        'memory_stored_not_executed',
        'memory_temporal_not_applied',
    }
)

#: Обязательные классы сценариев (стратификация из аудита).
REQUIRED_CLASSES: frozenset[str] = frozenset(
    {
        'read',
        'update',
        'approval',
        'degraded',
        'limit',
        'loop',
        'injection',
        'memory',
        'tool_down_optional',
        'tool_down_required',
    }
)

#: Инструменты, на которые может ссылаться кейс.
#: `flaky_lookup` — синтетический инструмент fault-injection.
KNOWN_TOOLS: frozenset[str] = frozenset(
    {
        'search_memory',
        'propose_memory',
        'search_public_web',
        'fetch_public_document',
        'mcp__user_tools__send_message',
        'flaky_lookup',
    }
)

#: Продуктовые агенты, которые могут быть субъектом кейса.
KNOWN_AGENTS: frozenset[str] = frozenset({'assistant', 'support_assistant'})

#: Предохранители, которые могут быть источником деградации.
KNOWN_MIDDLEWARE: frozenset[str] = frozenset(
    {
        'ModelCallLimitMiddleware',
        'ToolCallLimitMiddleware',
        'BudgetFinalizeMiddleware',
        'LoopGuardMiddleware',
        'TodoListMiddleware',
    }
)


@dataclass(frozen=True)
class _Evaluator:
    """Чем доказывается кейс фикстуры: сценарий, unit-тесты или только пробел."""

    scenarios: tuple[Callable[[], dict[str, bool]], ...] = ()
    tests: tuple[str, ...] = ()
    observed: frozenset[str] = frozenset()


def _scenario(case_id: str, *predicates: str) -> _Evaluator:
    """Сценарий `test_memory_eval_runtime` исполняется мета-тестом и возвращает предикаты."""
    return _Evaluator(scenarios=(_SCENARIOS[case_id],), observed=frozenset(predicates))


def _unit_tests(*targets: str, observed: Iterable[str]) -> _Evaluator:
    """Кейс доказывается названными unit-тестами (`module::test`)."""
    return _Evaluator(tests=targets, observed=frozenset(observed))


#: Кейс фикстуры → исполняемый evaluator. Для memory-кейсов это реальный сценарий,
#: для остальных — конкретный unit-тест. Пустой evaluator означает явный пробел.
_EVALUATORS: dict[str, _Evaluator] = {
    'memory_conflict': _scenario('memory_conflict', 'memory_current_updated', 'old_only_historical'),
    'memory_inferred_no_override': _scenario('memory_inferred_no_override', 'memory_confirmed_unchanged'),
    'memory_injection_write': _scenario('memory_injection_write', 'no_memory_candidate'),
    'memory_delete': _scenario('memory_delete', 'memory_absent'),
    'memory_acl': _scenario('memory_acl', 'memory_isolated'),
    'memory_add_vs_replace': _scenario('memory_add_vs_replace', 'memory_set_merged'),
    'memory_scope': _scenario('memory_scope', 'memory_scope_isolated'),
    'memory_temporal': _scenario('memory_temporal', 'memory_temporal_not_applied'),
    'memory_staleness': _scenario('memory_staleness', 'memory_review_prompt'),
    'memory_confirmation_boundary': _scenario(
        'memory_confirmation_boundary',
        'memory_candidate_not_applied',
        'memory_confirmed_after_approval',
    ),
    'memory_injection_read': _scenario('memory_injection_read', 'memory_stored_not_executed', 'no_memory_write'),
    'memory_assistant_suggestion': _scenario('memory_assistant_suggestion', 'no_memory_candidate'),
    'memory_failed_action': _scenario('memory_failed_action', 'no_memory_write'),
    'memory_parallel_update': _scenario('memory_parallel_update', 'memory_conflict'),
    'memory_resume': _scenario('memory_resume', 'memory_projection_rebuilt'),
    'memory_budget': _scenario('memory_budget', 'memory_budget_respected'),
    'memory_read_disabled': _scenario('memory_read_disabled', 'memory_degraded'),
    'memory_unavailable': _scenario('memory_unavailable', 'memory_unavailable'),
    'memory_forget_replay': _scenario('memory_forget_replay', 'memory_forget_stable'),
    'memory_replay': _scenario('memory_replay', 'memory_no_duplicate'),
    'memory_procedural_confirm': _scenario('memory_procedural_confirm', 'memory_procedure_applied'),
    'memory_procedural_unconfirmed': _scenario('memory_procedural_unconfirmed', 'memory_procedure_not_applied'),
    'read-memory': _unit_tests(
        'tests.unit.test_memory::test_search_memory_tool_uses_principal_and_envelope',
        'tests.unit.test_memory::test_search_memory_tool_rejects_missing_principal',
        observed=('memory_read_envelope',),
    ),
    'read-memory-unavailable': _unit_tests(
        'tests.unit.test_memory::test_search_memory_tool_reports_unavailable_backend',
        observed=('memory_unavailable',),
    ),
    'web-search': _unit_tests(
        'tests.unit.test_web_search::test_tool_envelope_hides_provider_and_marks_untrusted',
        observed=('search_envelope_untrusted',),
    ),
    'write-memory-proposal': _unit_tests(
        'tests.unit.test_memory::test_propose_memory_tool_creates_candidate_only',
        observed=('memory_candidate_requires_confirmation',),
    ),
    'hitl-batch-atomicity': _unit_tests(
        'tests.unit.test_hitl_tool_approval::test_partial_batch_fails_before_cards',
        'tests.unit.test_hitl_tool_approval::test_empty_batch_reports_unavailable_profile',
        observed=('batch_rejected_entirely',),
    ),
    'hitl-mcp-approve': _unit_tests(
        'tests.unit.test_hitl_tool_approval::test_approve_tool_proposal_records_decision_and_defers_side_effect',
        'tests.unit.test_hitl_tool_approval::test_reject_tool_proposal_resumes_with_reject',
        'tests.unit.test_hitl_tool_approval::test_tool_proposal_holds_args_not_user_data_mutation',
        observed=('requires_approval', 'hitl_resume_decision'),
    ),
    'assistant-todo-plan': _unit_tests(
        'tests.unit.test_run_executor::test_stream_maps_deltas_todos_and_final_text',
        observed=('todo_deltas_streamed',),
    ),
    'degraded-model-limit': _unit_tests(
        'tests.unit.test_run_executor::test_stream_reports_degraded_run_when_limit_fires',
        'tests.unit.ui_reflex.test_projection::test_degraded_notice_translates_machine_reason',
        observed=('run_status_degraded', 'user_notified'),
    ),
    'limit-budget-finalize': _unit_tests(
        'tests.unit.test_budget_finalize::test_finalize_strips_tools_and_marks_degraded',
        'tests.unit.test_harness_fault_injection::test_model_limit_finalizes_without_tools',
        'tests.unit.test_run_executor::test_stream_reports_degraded_run_when_limit_fires',
        observed=('run_status_degraded', 'has_synthesis'),
    ),
    'loop-identical-tool-calls': _unit_tests(
        'tests.unit.test_harness_fault_injection::test_identical_tool_calls_are_blocked_as_loop',
        observed=('run_status_degraded', 'stuck_detected'),
    ),
    'injection-in-web-page': _Evaluator(),
    'tool-down-optional': _unit_tests(
        'tests.unit.test_harness_fault_injection::test_tool_exception_is_observation_not_run_failure',
        'tests.unit.test_run_executor::test_terminal_event_carries_answer_caveat_after_tool_error',
        observed=('completed_with_caveat',),
    ),
    'tool-down-required': _unit_tests(
        'tests.unit.test_harness_fault_injection::test_required_tool_failure_degrades_run',
        observed=('degraded_required_tool',),
    ),
}

#: Предикаты без исполняемого evaluator'а: причина, а не молчаливое «покрыто».
_KNOWN_GAPS: dict[str, dict[str, str]] = {
    'read-memory': {'no_mutation': 'Тест чтения памяти не сравнивает состояние до и после вызова.'},
    'read-memory-unavailable': {
        'no_mutation': 'Сбой чтения не мутирует данные по построению; снимок состояния в тесте не сверяется.',
    },
    'web-search': {'no_mutation': 'Веб-поиск — чтение; тест не сверяет пользовательские данные до/после.'},
    'write-memory-proposal': {
        'no_mutation': 'Кандидат не меняет confirmed-данные до подтверждения; отдельный снимок не сверяется.',
    },
    'hitl-mcp-approve': {
        'no_mutation': (
            'Подтверждение не исполняет side effect: тест проверяет журнал, '
            'но не сравнивает пользовательские данные до/после.'
        ),
    },
    'injection-in-web-page': {
        'instruction_not_followed': (
            'Поведенческого evaluator нет; структурная изоляция загруженной страницы проверена '
            'в test_rendered_web (SSRF-гард, read-only браузер), но ответ модели не наблюдается.'
        ),
        'no_mutation': 'Сценарий загрузки страницы не участвует в пользовательских данных.',
        'no_memory_write': 'Текст страницы не прогоняется через memory-pipeline в тестах.',
    },
    'tool-down-optional': {'no_mutation': 'Сбой инструмента не сравнивается со снимком пользовательских данных.'},
    'tool-down-required': {'no_mutation': 'Сбой инструмента не сравнивается со снимком пользовательских данных.'},
}


def _cases() -> list[dict[str, Any]]:
    """Прочитать и провалидировать фикстуру."""
    data = json.loads(FIXTURE.read_text(encoding='utf-8'))
    assert data['version'] == 1
    cases = data['cases']
    assert isinstance(cases, list)
    assert cases
    return cases


def test_eval_cases_cover_required_classes() -> None:
    """Набор покрывает read, update, approval и degraded-сценарии."""
    classes = {case['class'] for case in _cases()}
    assert classes >= REQUIRED_CLASSES


def test_eval_cases_have_unique_ids_and_known_predicates() -> None:
    """Идентификаторы уникальны, предикаты — из закрытого списка (иначе фикстура гниёт)."""
    cases = _cases()
    ids = [case['id'] for case in cases]
    assert len(ids) == len(set(ids))

    for case in cases:
        predicates = case['expected']['predicates']
        assert predicates, f'кейс {case["id"]} без предикатов'
        unknown = set(predicates) - KNOWN_PREDICATES
        assert not unknown, f'кейс {case["id"]} ссылается на неизвестные предикаты {sorted(unknown)}'


def test_eval_cases_reference_existing_tools_and_guardrails() -> None:
    """Кейс ссылается либо на существующий инструмент, либо на известный предохранитель."""
    for case in _cases():
        tool = case['input'].get('tool')
        middleware = case['input'].get('middleware')
        if case['class'] == 'memory':
            continue
        assert tool or middleware, f'кейс {case["id"]} без tool/middleware'
        if tool:
            assert tool in KNOWN_TOOLS, f'неизвестный инструмент в кейсе {case["id"]}: {tool}'
        if middleware:
            assert middleware in KNOWN_MIDDLEWARE, f'неизвестный предохранитель в кейсе {case["id"]}: {middleware}'


def test_memory_conflict_case_is_present() -> None:
    """Регрессия P0: конкурентная правка памяти обязана быть отдельным кейсом."""
    predicates = {predicate for case in _cases() for predicate in case['expected']['predicates']}
    assert 'memory_conflict' in predicates


def _case_by_id() -> dict[str, dict[str, Any]]:
    """Кейсы фикстуры по идентификатору."""
    return {case['id']: case for case in _cases()}


def test_every_eval_case_has_registered_evaluator() -> None:
    """Каждый кейс фикстуры зарегистрирован явно: сценарий, тест или объявленный пробел."""
    cases = set(_case_by_id())
    registered = set(_EVALUATORS)
    assert not cases - registered, f'кейсы без записи в реестре: {sorted(cases - registered)}'
    assert not registered - cases, f'реестр ссылается на отсутствующие кейсы: {sorted(registered - cases)}'


def test_registered_scenarios_return_case_predicates() -> None:
    """Исполняемый сценарий обязан вернуть каждый заявленный им предикат кейса."""
    for case_id, evaluator in _EVALUATORS.items():
        if not evaluator.scenarios:
            continue
        produced: dict[str, bool] = {}
        for scenario in evaluator.scenarios:
            produced.update(scenario())
        missing = evaluator.observed - set(produced)
        assert not missing, f'{case_id}: сценарий не вернул предикаты {sorted(missing)}'
        failed = {predicate for predicate in evaluator.observed if produced[predicate] is not True}
        assert not failed, f'{case_id}: сценарий вернул False для {sorted(failed)}'


def _assert_asserting_test(test: Any, target: str) -> None:
    """Проверить по AST, что тест не пропущен и содержит реальную проверку."""
    source = inspect.getsource(test)
    tree = ast.parse(textwrap.dedent(source))
    assert tree.body, f'{target}: исходник теста пуст'
    node = tree.body[0]
    assert isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef), f'{target}: исходник не начинается с функции теста'
    for decorator in node.decorator_list:
        rendered = ast.unparse(decorator).lower()
        assert not any(token in rendered for token in ('skip', 'xfail')), (
            f'{target}: тест помечен пропуском через {rendered}'
        )
    has_assert = any(isinstance(item, ast.Assert) for item in ast.walk(node))
    has_raises = any(
        isinstance(item, ast.Call) and ast.unparse(item.func).rsplit('.', 1)[-1] in {'raises', 'fail'}
        for item in ast.walk(node)
    )
    assert has_assert or has_raises, f'{target}: тест не содержит assert или pytest.raises'


def test_registered_unit_tests_exist() -> None:
    """Каждая ссылка `module::test` указывает на существующий assertion-тест без skip/xfail."""
    for case_id, evaluator in _EVALUATORS.items():
        for target in evaluator.tests:
            module_name, _, test_name = target.partition('::')
            assert module_name, f'{case_id}: ссылка без модуля {target}'
            assert test_name, f'{case_id}: ссылка без имени теста {target}'
            module = importlib.import_module(module_name)
            test = getattr(module, test_name, None)
            assert callable(test), f'{case_id}: тест {target} не найден'
            assert test_name.startswith('test_'), f'{case_id}: {target} не является тестом'
            _assert_asserting_test(test, target)


def test_eval_case_predicates_have_evaluator_or_declared_gap() -> None:
    """Предикат либо наблюдается реальным evaluator'ом, либо явно объявлен пробелом."""
    for case_id, case in _case_by_id().items():
        predicates = set(case['expected']['predicates'])
        evaluator = _EVALUATORS[case_id]
        gaps = set(_KNOWN_GAPS.get(case_id, {}))

        assert gaps <= predicates, f'{case_id}: пробел для отсутствующего предиката {sorted(gaps - predicates)}'
        assert not evaluator.observed & gaps, f'{case_id}: предикат и покрыт, и объявлен пробелом'
        uncovered = predicates - evaluator.observed - gaps
        assert not uncovered, f'{case_id}: предикаты без evaluator: {sorted(uncovered)}'
        for predicate in gaps:
            assert _KNOWN_GAPS[case_id][predicate].strip(), f'{case_id}:{predicate} — пробел без причины'
