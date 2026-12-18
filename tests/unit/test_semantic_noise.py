"""Проверки эвристик `scripts/quality/semantic_noise.py` на синтетических файлах."""

from __future__ import annotations

from typing import TYPE_CHECKING

import scripts.quality.semantic_noise as noise
from scripts.quality.semantic_noise import scan

if TYPE_CHECKING:
    from pathlib import Path


def _write(tmp_path: Path, source: str, name: str = 'sample.py') -> Path:
    path = tmp_path / name
    path.write_text(source, encoding='utf-8')
    return path


def _rules(path: Path) -> list[str]:
    return [finding.rule for finding in scan([path])]


def test_explicit_script_path_is_not_scanned_against_itself() -> None:
    """Явный путь-аргумент не сканирует сам скрипт.

    Pre-commit передаёт staged-файлы поимённо; docstring правил содержит
    слова-маркеры N9, поэтому собственный модуль исключяется в любом режиме.
    """
    findings = scan([noise.SELF])

    assert findings == []


def test_docstring_with_local_rule_and_reference_is_allowed(tmp_path: Path) -> None:
    """Ссылка на каноническое обоснование рядом с локальным правилом — не шум."""
    path = _write(
        tmp_path,
        'def f() -> None:\n'
        '    """Сделать X.\n\n'
        '    Идемпотентность держит уникальный индекс (см. docs/arch/src_application_runs.md).\n'
        '    """\n',
    )

    assert 'N1' not in _rules(path)


def test_pointer_only_reference_is_reported(tmp_path: Path) -> None:
    """«См. docs/...» без правила на месте — ошибка N1."""
    path = _write(tmp_path, 'def f() -> None:\n    """См. docs/arch/src_application_runs.md."""\n')

    assert 'N1' in _rules(path)


def test_reference_inside_string_literal_is_ignored(tmp_path: Path) -> None:
    """SQL/промпт в литерале не считается docstring и не даёт N1."""
    path = _write(tmp_path, "PROMPT = '''см. docs/arch/src_application.md'''\n")

    assert 'N1' not in _rules(path)


def test_todo_in_string_literal_is_ignored_but_comment_is_reported(tmp_path: Path) -> None:
    """N9 ищет маркеры в комментариях/docstrings, а не в тестовых данных."""
    literal = _write(tmp_path, "DATA = {'marker': 'TODO: not a comment'}\n")
    assert 'N9' not in _rules(literal)

    comment = _write(tmp_path, '# TODO: убрать после релиза\nVALUE = 1\n')
    assert 'N9' in _rules(comment)


def test_inline_noqa_lines_do_not_form_comment_block(tmp_path: Path) -> None:
    """Строчные `# noqa` после кода — примечания к строкам, а не блок N2."""
    path = _write(
        tmp_path,
        'import a  # noqa: F401\nimport b  # noqa: F401\nimport c  # noqa: F401\nimport d  # noqa: F401\n',
    )

    assert 'N2' not in _rules(path)


def test_standalone_comment_block_of_four_is_error(tmp_path: Path) -> None:
    """Четыре подряд идущие строки `#` остаются ошибкой N2."""
    path = _write(tmp_path, '# один\n# два\n# три\n# четыре\nVALUE = 1\n')

    findings = [finding for finding in scan([path]) if finding.rule == 'N2']

    assert findings
    assert findings[0].error is True


def test_quoted_agents_md_name_near_rule_word_is_allowed(tmp_path: Path) -> None:
    """Имя `AGENTS.md` в кавычках — литерал данных, а не ссылка на правило."""
    path = _write(
        tmp_path,
        'def f() -> None:\n    """Ключ контракта \'AGENTS.md\' хранится в Store профиля."""\n',
    )

    assert 'N1' not in _rules(path)


def test_bare_agents_md_rule_reference_is_reported(tmp_path: Path) -> None:
    """Ссылка на `AGENTS.md` как на источник правила остаётся ошибкой N1."""
    path = _write(tmp_path, 'def f() -> None:\n    """Согласно AGENTS.md правила проекта запрещают это."""\n')

    assert 'N1' in _rules(path)


def test_toml_comment_block_of_four_is_error(tmp_path: Path) -> None:
    """В `.toml` четыре подряд идущих `#` — ошибка N2, как и в Python."""
    path = _write(
        tmp_path,
        '# один\n# два\n# три\n# четыре\nkey = "value"\n',
        name='sample.toml',
    )

    findings = [finding for finding in scan([path]) if finding.rule == 'N2']

    assert findings
    assert findings[0].error is True


def test_toml_legend_block_is_allowed(tmp_path: Path) -> None:
    """Блок-словарь значений с первой строкой `#: legend <id>` из лимита исключён."""
    path = _write(
        tmp_path,
        '#: legend data-tier\n'
        '# tier: T1 — System of Record; T2 — Execution State; T3 — Transport\n'
        '# pii: none — данных о человеке нет; personal — метаданные\n'
        '# deletion: explicit — явный DELETE; cascade — FK-каскад; sweep — очистка\n'
        '# source: system_of_record | derived | transport\n'
        '# retention: account | conversation | run | ttl | lifetime\n'
        'key = "value"\n',
        name='sample.toml',
    )

    assert _rules(path) == []


def test_legend_marker_must_start_the_block(tmp_path: Path) -> None:
    """Метка не на первой строке блока не снимает ошибку N2."""
    path = _write(
        tmp_path,
        '# пояснение\n#: legend data-tier\n# tier: T1\n# pii: personal\nkey = "value"\n',
        name='sample.toml',
    )

    assert 'N2' in _rules(path)


def test_commented_config_example_is_not_a_block(tmp_path: Path) -> None:
    """Закомментированные шаблоны секций и присваиваний — примеры, а не блок."""
    path = _write(
        tmp_path,
        '# Пример сервера (не активирован):\n'
        '# [[servers]]\n'
        '# name = "local_tools"\n'
        '# transport = "stdio"\n'
        '# enabled = false\n'
        '# args = ["some-mcp-server"]\n'
        'key = "value"\n',
        name='sample.toml',
    )

    assert _rules(path) == []


def test_long_block_with_document_reference_is_n1b(tmp_path: Path) -> None:
    """Блок длиннее трёх строк со ссылкой на документ — пересказ: ошибка N1b."""
    path = _write(
        tmp_path,
        '# Логика описана в docs/arch/deployment.md:\n'
        '# сначала миграции, затем cron, затем проверка ledger\n'
        '# и только после этого снимается блокировка\n'
        '# повторный запуск ничего не меняет\n'
        'key = "value"\n',
        name='sample.toml',
    )

    findings = [finding for finding in scan([path]) if finding.rule == 'N1b']

    assert findings
    assert findings[0].error is True


def test_legend_marker_covers_document_reference(tmp_path: Path) -> None:
    """Легенда со ссылкой на документ не даёт N1b: это словарь, а не пересказ."""
    path = _write(
        tmp_path,
        '#: legend data-tier\n'
        '# tier: T1 — System of Record; T2 — Execution State; T3 — Transport\n'
        '# pii: none — нет данных о человеке; personal — метаданные\n'
        '# deletion: explicit — DELETE; cascade — FK; sweep — очистка (docs/arch/security.md)\n'
        'key = "value"\n',
        name='sample.toml',
    )

    assert _rules(path) == []


def test_toml_three_line_block_is_not_reported(tmp_path: Path) -> None:
    """В `.toml` три строки подряд — штатная длина пояснения, находок нет."""
    path = _write(
        tmp_path,
        '# один\n# два\n# три\nkey = "value"\n',
        name='sample.toml',
    )

    assert _rules(path) == []


def test_shell_shebang_does_not_start_block(tmp_path: Path) -> None:
    """Shebang — не строка блока: три строки после него не дают ошибки."""
    path = _write(
        tmp_path,
        '#!/usr/bin/env sh\n# один\n# два\n# три\nset -eu\n',
        name='sample.sh',
    )

    assert _rules(path) == []


def test_shell_usage_block_of_four_is_error(tmp_path: Path) -> None:
    """В `.sh` четыре строки комментария подряд — ошибка N2."""
    path = _write(
        tmp_path,
        '#!/usr/bin/env sh\n# usage: script.sh run\n# один\n# два\n# три\nset -eu\n',
        name='sample.sh',
    )

    findings = [finding for finding in scan([path]) if finding.rule == 'N2']

    assert findings
    assert findings[0].error is True


def test_toml_multiline_value_is_data_not_comments(tmp_path: Path) -> None:
    """Строки `#` внутри многострочного значения — данные (подписи i18n)."""
    path = _write(
        tmp_path,
        '[labels]\nnote = """\n# один\n# два\n# три\n# четыре\n"""\n',
        name='ru.toml',
    )

    assert _rules(path) == []


def test_python_three_line_block_stays_warning(tmp_path: Path) -> None:
    """В Python три строки подряд — предупреждение, а не ошибка: поведение прежнее."""
    path = _write(tmp_path, '# один\n# два\n# три\nVALUE = 1\n')

    findings = [finding for finding in scan([path]) if finding.rule == 'N2']

    assert findings
    assert findings[0].error is False


def test_bench_local_directory_is_excluded(tmp_path: Path) -> None:
    """Локальный untracked-каталог `.bench` не попадает в проверку шума."""
    bench = tmp_path / '.bench'
    bench.mkdir()
    _write(bench, '# один\n# два\n# три\n# четыре\nVALUE = 1\n')

    assert scan([tmp_path]) == []
