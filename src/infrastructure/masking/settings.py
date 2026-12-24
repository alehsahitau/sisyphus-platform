"""Конфигурация маскирования секретов и PII.

Клиент конфигурации на базе `BaseAppConfig` (`MaskingConfig`). Файла
`config/masking.toml` намеренно нет: все значения — дефолты класса и правила
`masking/rules.py`; файл из одних дефолтов замораживал бы их. Из кода вынесены
заглушки, границы алгоритма Луна, регулярки «секретных» имён ключей и меток
документов, а также состав активного набора правил (`strict`, `disabled_tags`);
стенд переопределяет их env `MASK_*` или dotenv-файлами.

В коде осознанно оставлены сами наборы правил (`src/infrastructure/masking/rules.py`):
у части из них есть python-валидатор (алгоритм Луна), который в toml не выражается,
а порядок альтернации в скомпилированной регулярке — это логика, а не настройка.

Загрузка ленивая: `app_config` импортирует `mask_data` на уровне модуля, поэтому
`masker` не имеет права импортировать этот модуль на уровне модуля — иначе получим
цикл `app_config -> masker -> masking.settings -> app_config`.

Example:
    ```python
    from src.infrastructure.masking.settings import MaskingConfig

    config = MaskingConfig.load()
    config.active_rules()  # набор правил с учётом strict и disabled_tags
    ```
"""

from __future__ import annotations

import re
from typing import ClassVar

from pydantic import Field, field_validator

from src.infrastructure.config.app_config import BaseAppConfig
from src.infrastructure.masking.rules import PII_RULES, PLACEHOLDER_RULE, SECRET_RULES, STRICT_RULES, MaskRule


class MaskingConfig(BaseAppConfig):
    """Конфиг слоя маскирования.

    Attributes:
        secret_placeholder: Заглушка вместо значения, найденного по имени ключа.
        document_placeholder: Заглушка вместо номера после метки документа.
        key_aware: Включить проходы по именам ключей и меткам документов.
        strict: Добавить `STRICT_RULES` (IP, MAC, длинные hex и цифры).
        disabled_tags: Теги правил, которые нужно исключить из набора.
        card_min_digits: Минимальная длина номера карты.
        card_max_digits: Максимальная длина номера карты.
        luhn_double_limit: Порог и поправка удвоенной цифры в алгоритме Луна.
        sensitive_key_pattern: Регулярка «секретных» имён ключей.
        document_label_pattern: Регулярка меток документов и счетов.
    """

    model_config = BaseAppConfig.build_config(env_prefix='MASK_')

    config_files: ClassVar[tuple[str, ...]] = ()

    secret_placeholder: str = '<SECRET>'  # noqa: S105 - плейсхолдер маскирования, не секрет
    document_placeholder: str = '<DOC_ID>'
    key_aware: bool = True
    strict: bool = False
    disabled_tags: frozenset[str] = frozenset()
    card_min_digits: int = Field(default=13, gt=0)
    card_max_digits: int = Field(default=19, gt=0)
    luhn_double_limit: int = Field(default=9, gt=0)
    sensitive_key_pattern: str = (
        r'(?:api[_-]?keys?|apikey|secret[_a-z]*|passwords?|passwd|pwd|tokens?|access[_-]?key|refresh[_-]?token'
        r'|private[_-]?key|client[_-]?secret|authorization|auth[_-]?token|credentials?|dsn|conn(?:ection)?[_-]?string'
        r'|session[_-]?id|cookie|set-cookie)'
    )
    document_label_pattern: str = (
        r'(?:инн|огрн(?:ип)?|кпп|снилс|паспорт(?:а)?|passport|карт[аыуе]|card|счет|счёт|account|iban|bic|бик)'
    )

    @field_validator('sensitive_key_pattern', 'document_label_pattern')
    @classmethod
    def _compilable(cls, value: str) -> str:
        """Проверить, что шаблон компилируется.

        Args:
            value: Регулярное выражение из источника конфигурации.

        Returns:
            То же значение.

        Raises:
            ValueError: Если шаблон не компилируется.
        """
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f'некорректное регулярное выражение: {exc}') from exc
        return value

    def active_rules(self) -> tuple[MaskRule, ...]:
        """Собрать набор правил по настройкам.

        Порядок значим: `PLACEHOLDER_RULE` идёт первым и защищает уже
        подставленные заглушки от повторной обработки.

        Returns:
            Правила в порядке приоритета.
        """
        rules = (PLACEHOLDER_RULE, *SECRET_RULES, *PII_RULES, *(STRICT_RULES if self.strict else ()))
        if not self.disabled_tags:
            return rules
        return tuple(rule for rule in rules if rule.tag not in self.disabled_tags)

    def check_invariants(self) -> None:
        """Проверить согласованность конфига маскирования.

        Raises:
            ValueError: Если границы номера карты противоречивы, заглушки не
                похожи на заглушки либо в production ослаблено маскирование.
        """
        if self.card_min_digits > self.card_max_digits:
            raise ValueError(f'card_min_digits={self.card_min_digits} больше card_max_digits={self.card_max_digits}')

        # Правило PLACEHOLDER_RULE ищет `<UPPER_CASE>`: заглушка вне этого формата
        # будет обработана повторно, и маскирование потеряет идемпотентность.
        for name, value in (
            ('secret_placeholder', self.secret_placeholder),
            ('document_placeholder', self.document_placeholder),
        ):
            if not re.fullmatch(r'<[A-Z_]{2,}>', value):
                raise ValueError(f'{name}={value!r} должен иметь вид <UPPER_CASE>')

        if not self.is_production:
            return

        if not self.key_aware:
            raise ValueError('key_aware=False запрещён в production: секреты под своими именами уедут в логи')
        if self.disabled_tags:
            raise ValueError(f'в production нельзя отключать правила маскирования: {sorted(self.disabled_tags)}')
