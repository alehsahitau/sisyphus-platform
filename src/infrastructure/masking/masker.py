"""Маскирование секретов и персональных данных перед выводом в логи и трассировки.

Обработка идёт в три прохода:

    1. `key=value` — значения рядом с «секретными» именами ключей
       (`api_key`, `password`, `token`, ...) в JSON, env, query-строках и kwargs;
    2. контекстные идентификаторы — `ИНН 7707083893`, `card: 4242 4242 4242 4242`,
       где сам номер без метки замаскировать нельзя без ложных срабатываний;
    3. одна скомпилированная альтернация из активного набора правил
       (секреты провайдеров, JWT, PEM-ключи, credentials в DSN, e-mail, карты, телефоны).

Уже подставленные заглушки (`<EMAIL>`) повторно не обрабатываются, поэтому
маскирование идемпотентно.

Все настраиваемые значения (заглушки, регулярки имён ключей и меток документов,
состав набора правил) — дефолты `MaskingConfig`; файла `config/masking.toml` нет,
переопределение идёт через env `MASK_*` и dotenv-файлы стенда. Конфиг
подтягивается лениво, при первом маскировании: модуль импортируется из
`app_config`, и жадный импорт настроек замкнул бы цикл.

Example:
    ```python
    from src.infrastructure.masking import mask_data, mask_text

    mask_text('Authorization: Bearer eyJhbGciOi.eyJzdWIi.sig')  # -> '<BEARER_TOKEN>'
    mask_data({'password': 'hunter2', 'ids': [1, 2]})  # -> {'password': '<SECRET>', 'ids': [1, 2]}
    ```

Note:
    Кэширование результатов намеренно отсутствует: держать исходные секреты
    в долгоживущем `lru_cache` небезопасно, а один проход регулярки дешевле
    промаха по кэшу.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from src.infrastructure.masking.rules import PLACEHOLDER_RULE, MaskRule

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from src.infrastructure.masking.settings import MaskingConfig


class Masker:
    """Маскировщик текста и структур данных.

    Экземпляр компилирует правила один раз и потокобезопасен на чтение.
    """

    __slots__ = (
        '_combined',
        '_config',
        '_context_re',
        '_key_value_re',
        '_rules',
        '_sensitive_key_re',
        '_tags',
        '_validators',
    )

    def __init__(self, config: MaskingConfig, rules: Sequence[MaskRule] | None = None) -> None:
        """Скомпилировать правила.

        Args:
            config: Конфиг маскирования: заглушки, шаблоны, состав правил.
            rules: Явный набор правил в порядке приоритета; при `None` берётся
                `config.active_rules()`.
        """
        self._config = config
        self._rules = tuple(rules) if rules is not None else config.active_rules()
        self._tags: dict[str, str] = {}
        self._validators: dict[str, Callable[[str], bool] | None] = {}

        parts: list[str] = []
        for index, rule in enumerate(self._rules):
            group = f'g{index}'
            self._tags[group] = rule.tag
            self._validators[group] = rule.validator
            parts.append(f'(?P<{group}>{rule.pattern})')

        self._combined = re.compile('|'.join(parts))
        self._sensitive_key_re = re.compile(rf'^(?:{config.sensitive_key_pattern})$', re.IGNORECASE)
        self._key_value_re = self._build_key_value_re() if config.key_aware else None
        self._context_re = self._build_context_re() if config.key_aware else None

    def mask(self, text: str) -> str:
        """Замаскировать строку.

        Args:
            text: Исходный текст.

        Returns:
            Текст с заменёнными секретами и персональными данными.
        """
        if self._key_value_re is not None:
            text = self._key_value_re.sub(self._replace_key_value, text)
        text = self._combined.sub(self._replace_match, text)
        if self._context_re is not None:
            text = self._context_re.sub(self._replace_context, text)
        return text

    def mask_any(self, data: Any) -> Any:
        """Замаскировать произвольную структуру данных.

        Ключи словарей проверяются на «секретность»: значение под ключом
        `password` скрывается целиком, даже если само по себе не похоже на секрет.

        Args:
            data: Строка, байты, словарь, последовательность, множество или скаляр.

        Returns:
            Структура того же типа с замаскированными значениями.
        """
        if isinstance(data, str):
            return self.mask(data)
        if isinstance(data, bytes):
            return self.mask(data.decode('utf-8', errors='replace')).encode('utf-8')
        if isinstance(data, Mapping):
            return self.mask_mapping(data)
        if isinstance(data, (list, tuple)):
            return type(data)(self.mask_any(item) for item in data)
        if isinstance(data, set):
            return {self.mask_any(item) for item in data}
        return data

    def mask_mapping(self, data: Mapping[Any, Any]) -> dict[Any, Any]:
        """Замаскировать словарь с учётом имён ключей.

        Args:
            data: Исходное отображение.

        Returns:
            Новый словарь с замаскированными значениями.
        """
        masked: dict[Any, Any] = {}
        for key, value in data.items():
            if isinstance(key, str) and self.is_sensitive_key(key):
                masked[key] = self._config.secret_placeholder
            else:
                masked[key] = self.mask_any(value)
        return masked

    def is_sensitive_key(self, key: str) -> bool:
        """Проверить, похоже ли имя ключа на секрет.

        Args:
            key: Имя поля или ключа словаря.

        Returns:
            `True`, если имя совпадает с `sensitive_key_pattern`.
        """
        return self._sensitive_key_re.search(key) is not None

    def extended(self, *extra: MaskRule) -> Masker:
        """Создать маскировщик с дополнительными правилами.

        Args:
            extra: Правила, добавляемые перед PII-правилами.

        Returns:
            Новый экземпляр `Masker`.
        """
        return Masker(self._config, (PLACEHOLDER_RULE, *extra, *self._rules[1:]))

    def without(self, *tags: str) -> Masker:
        """Создать маскировщик без правил с указанными тегами.

        Args:
            tags: Теги, которые нужно исключить (например, `'DATE'`).

        Returns:
            Новый экземпляр `Masker`.
        """
        excluded = set(tags)
        return Masker(self._config, tuple(rule for rule in self._rules if rule.tag not in excluded))

    @property
    def tags(self) -> tuple[str, ...]:
        """Теги активных правил.

        Returns:
            Кортеж тегов в порядке приоритета.
        """
        return tuple(rule.tag for rule in self._rules if rule.tag)

    def _build_key_value_re(self) -> re.Pattern[str]:
        """Собрать регулярку для пар «секретный ключ — значение».

        Returns:
            Скомпилированный шаблон с группами `key`, `quote`, `scheme`, `value`.
        """
        return re.compile(
            rf'(?i)(?P<key>\b{self._config.sensitive_key_pattern}\b["\']?\s*(?:[:=]{{1,2}}|=>)\s*)'
            r'(?P<quote>["\']?)(?P<scheme>(?:bearer|basic|token)\s+)?(?P<value>[^\s"\',;)&}\]]{3,})(?P=quote)'
        )

    def _build_context_re(self) -> re.Pattern[str]:
        """Собрать регулярку для идентификаторов рядом с метками документов.

        Returns:
            Скомпилированный шаблон с группами `label`, `value`.
        """
        return re.compile(
            rf'(?i)(?P<label>\b{self._config.document_label_pattern}\b\W{{0,4}})(?P<value>(?:\d[ -]?){{6,25}}\d)',
        )

    def _replace_key_value(self, match: re.Match[str]) -> str:
        """Заменить значение секретного ключа заглушкой.

        Args:
            match: Совпадение шаблона `key=value`.

        Returns:
            Строка с сохранённым именем ключа и скрытым значением.
        """
        quote = match.group('quote')
        scheme = match.group('scheme') or ''
        return f'{match.group("key")}{quote}{scheme}{self._config.secret_placeholder}{quote}'

    def _replace_context(self, match: re.Match[str]) -> str:
        """Заменить идентификатор после метки документа.

        Args:
            match: Совпадение шаблона «метка + номер».

        Returns:
            Строка с сохранённой меткой и скрытым номером.
        """
        return f'{match.group("label")}{self._config.document_placeholder}'

    def _replace_match(self, match: re.Match[str]) -> str:
        """Подобрать заглушку для сработавшего правила.

        Args:
            match: Совпадение комбинированной регулярки.

        Returns:
            Заглушка либо исходный фрагмент, если правило пустое или валидатор отверг совпадение.
        """
        group = match.lastgroup
        if group is None:
            return match.group(0)

        tag = self._tags.get(group, '')
        if not tag:
            return match.group(0)

        validator = self._validators.get(group)
        fragment = match.group(0)
        if validator is not None and not validator(fragment):
            return fragment
        return f'<{tag}>'


#: Маскировщик по умолчанию; собирается при первом обращении.
_DEFAULT_MASKER: Masker | None = None

#: Флаг первичной сборки: конфигурация маскирования сама пишет в лог, а логгер
#: зовёт маскировку — без флага это бесконечная рекурсия (вплоть до падения).
_BUILDING: list[bool] = [False]


def get_masker() -> Masker:
    """Вернуть маскировщик по умолчанию, собрав его при первом вызове.

    Импорт `MaskingConfig` выполняется здесь, а не на уровне модуля: `app_config`
    зависит от `mask_data`, и жадный импорт настроек дал бы цикл.

    Returns:
        Маскировщик, собранный по дефолтам `MaskingConfig` и env `MASK_*`.
    """
    global _DEFAULT_MASKER  # noqa: PLW0603 - один маскировщик на процесс

    if _DEFAULT_MASKER is None:
        from src.infrastructure.masking.settings import MaskingConfig  # noqa: PLC0415 - разрыв цикла импорта

        if _BUILDING[0]:
            # Рекурсивный вызов из записи лога, которую породила сборка конфига:
            # берём маскировщик на дефолтах, чтобы не строить конфиг повторно.
            return Masker(MaskingConfig.model_construct())
        _BUILDING[0] = True
        try:
            _DEFAULT_MASKER = Masker(MaskingConfig.load())
        finally:
            _BUILDING[0] = False
    return _DEFAULT_MASKER


def reset_masker() -> None:
    """Сбросить маскировщик по умолчанию.

    Нужен в тестах и после `MaskingConfig.reload()`: правила компилируются один
    раз, поэтому изменение конфига само по себе не подхватывается.
    """
    global _DEFAULT_MASKER  # noqa: PLW0603 - один маскировщик на процесс

    _DEFAULT_MASKER = None


def is_sensitive_key(key: str) -> bool:
    """Проверить, похоже ли имя ключа на секрет.

    Args:
        key: Имя поля или ключа словаря.

    Returns:
        `True`, если имя совпадает с `sensitive_key_pattern` из конфигурации.
    """
    return get_masker().is_sensitive_key(key)


def mask_text(text: str) -> str:
    """Замаскировать строку маскировщиком по умолчанию.

    Args:
        text: Исходный текст.

    Returns:
        Замаскированный текст.
    """
    return get_masker().mask(text)


def mask_data(data: Any) -> Any:
    """Замаскировать произвольные данные маскировщиком по умолчанию.

    Args:
        data: Любая структура данных.

    Returns:
        Копия структуры с замаскированными значениями.
    """
    return get_masker().mask_any(data)
