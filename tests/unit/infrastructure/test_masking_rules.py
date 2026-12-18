"""Правила маскирования секретов и персональных данных.

Проверяются реальные наборы правил, валидатор Луна, проход по именам ключей,
строгий режим, отключение тегов и invariants production-конфига.
"""

from __future__ import annotations

import pytest

from src.infrastructure.config.app_config import Environment
from src.infrastructure.masking.masker import Masker, mask_data
from src.infrastructure.masking.rules import luhn_valid
from src.infrastructure.masking.settings import MaskingConfig

_AWS_KEY = 'AKIAIOSFODNN7EXAMPLE'
_AWS_KEY_TAIL = 'A' * 16
_GOOGLE_KEY = 'AIza' + 'A' * 35
_GITHUB_TOKEN = 'ghp_' + 'A' * 36
_SLACK_TOKEN = 'xoxb-1234567890-abcdef'  # noqa: S105 - тестовый токен
_STRIPE_KEY = 'sk_live_' + 'A1' * 12
_TELEGRAM_TOKEN = '123456789:' + 'A' * 35
_HF_TOKEN = 'hf_' + 'A' * 24
_LANGFUSE_KEY = 'pk-lf-0123456789abcdef'
_PRIVATE_KEY = '-----BEGIN RSA PRIVATE KEY-----\nsecret\n-----END RSA PRIVATE KEY-----'
_JWT = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature1234567890'
_API_KEY = 'sk-ant-1234567890abcdefghij'


@pytest.fixture
def masker() -> Masker:
    """Маскировщик с реальным конфигом по умолчанию."""
    return Masker(MaskingConfig())


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        pytest.param(_PRIVATE_KEY, '<PRIVATE_KEY>', id='private-key'),
        pytest.param(_JWT, '<JWT>', id='jwt'),
        pytest.param('Bearer abcdefghijklmnop', '<BEARER_TOKEN>', id='bearer'),
        pytest.param(_AWS_KEY, '<AWS_ACCESS_KEY>', id='aws'),
        pytest.param(_GOOGLE_KEY, '<GOOGLE_API_KEY>', id='google'),
        pytest.param(_GITHUB_TOKEN, '<GITHUB_TOKEN>', id='github'),
        pytest.param(_SLACK_TOKEN, '<SLACK_TOKEN>', id='slack'),
        pytest.param(_STRIPE_KEY, '<STRIPE_KEY>', id='stripe'),
        pytest.param(_TELEGRAM_TOKEN, '<TELEGRAM_TOKEN>', id='telegram'),
        pytest.param(_HF_TOKEN, '<HUGGINGFACE_TOKEN>', id='huggingface'),
        pytest.param(_LANGFUSE_KEY, '<LANGFUSE_KEY>', id='langfuse'),
        pytest.param(_API_KEY, '<API_KEY>', id='api-key'),
    ],
)
def test_secret_rules_replace_value_with_tag(masker: Masker, raw: str, expected: str) -> None:
    """Секреты провайдеров и ключи заменяются своим тегом."""
    # Act
    masked = masker.mask(raw)

    # Assert
    assert masked == expected
    assert masker.mask(masked) == masked


@pytest.mark.parametrize('prefix', ['AKIA', 'ASIA', 'ABIA', 'ACCA'])
def test_aws_key_prefixes_are_masked(masker: Masker, prefix: str) -> None:
    """AWS принимает все закреплённые префиксы ключей."""
    assert masker.mask(prefix + _AWS_KEY_TAIL) == '<AWS_ACCESS_KEY>'


@pytest.mark.parametrize('prefix', ['ghp', 'gho', 'ghu', 'ghs', 'ghr'])
def test_github_token_prefixes_are_masked(masker: Masker, prefix: str) -> None:
    """GitHub-токены с любым известным префиксом скрываются."""
    assert masker.mask(prefix + '_' + 'A' * 36) == '<GITHUB_TOKEN>'


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        pytest.param('ivan.petrov@example.com', '<EMAIL>', id='email'),
        pytest.param('4111 1111 1111 1111', '<CARD>', id='card-spaces'),
        pytest.param('4242-4242-4242-4242', '<CARD>', id='card-dashes'),
        pytest.param('4111111111111111', '<CARD>', id='card-digits'),
        pytest.param('4000000000000002', '<CARD>', id='card-16-digits'),
        pytest.param('4000000000006', '<CARD>', id='card-13-digits'),
        pytest.param('4000000000000000006', '<CARD>', id='card-19-digits'),
        pytest.param('DE89 3704 0044 0532 0130 00', '<IBAN>', id='iban'),
        pytest.param('123-456-789 01', '<SNILS>', id='snils'),
        pytest.param('45 09 123456', '<PASSPORT>', id='passport-ru'),
        pytest.param('AB1234567', '<PASSPORT>', id='passport-ab'),
        pytest.param('A123456789', '<PASSPORT>', id='passport-letter'),
        pytest.param('АБ 123456', '<PASSPORT>', id='passport-cyrillic'),
        pytest.param('2026-12-15', '<DATE>', id='date-iso'),
        pytest.param('15.12.2026', '<DATE>', id='date-dotted'),
        pytest.param('+7 (999) 123-45-67', '<PHONE>', id='phone-plus'),
        pytest.param('8 999 123-45-67', '<PHONE>', id='phone-eight'),
        pytest.param('40817810099910004312', '<ACCOUNT>', id='account-20-digits'),
    ],
)
def test_pii_rules_replace_value_with_tag(masker: Masker, raw: str, expected: str) -> None:
    """Персональные данные заменяются тегом правила."""
    # Act
    masked = masker.mask(raw)

    # Assert
    assert masked == expected
    assert masker.mask(masked) == masked


@pytest.mark.parametrize(
    'raw',
    ['4111 1111 1111 1112', '4242-4242-4242-4241', '1234567890123', '4081781009991000431'],
)
def test_card_with_invalid_luhn_is_kept(masker: Masker, raw: str) -> None:
    """Невалидный номер карты остаётся как есть и не уходит в ACCOUNT."""
    assert masker.mask(raw) == raw


def test_twenty_digit_account_is_masked_as_account(masker: Masker) -> None:
    """Ровно 20 цифр без разделителей — счёт, а не отвергнутая CARD-кандидатура."""
    # Act
    masked = masker.mask('40817810099910004312')

    # Assert
    assert masked == '<ACCOUNT>'
    assert masker.mask('4111111111111111') == '<CARD>'


def test_luhn_validator_checks_length_and_checksum() -> None:
    """Валидатор Луна отвергает короткие и испорченные номера."""
    assert luhn_valid('4111 1111 1111 1111') is True
    assert luhn_valid('4111 1111 1111 1112') is False
    assert luhn_valid('411111111111') is False


def test_dsn_credentials_masked_but_host_kept(masker: Masker) -> None:
    """В DSN скрывается пара логин-пароль, адрес хоста остаётся для отладки."""
    # Act
    masked = masker.mask('postgresql://alice:s3cr3t@db.internal:5432/app')

    # Assert
    assert masked == 'postgresql://<CREDENTIALS>@db.internal:5432/app'
    assert 'alice' not in masked
    assert 's3cr3t' not in masked


def test_sensitive_key_masks_whole_value(masker: Masker) -> None:
    """Значение под секретным именем ключа скрывается целиком."""
    # Act
    masked = masker.mask_any({'dsn': 'postgresql://alice:s3cr3t@db.internal/app', 'max_tokens': 4096})

    # Assert
    assert masked == {'dsn': '<SECRET>', 'max_tokens': 4096}


def test_strict_rules_add_network_and_long_secret_masks(masker: Masker) -> None:
    """Строгий режим добавляет IP, MAC, длинные hex и длинные числа."""
    # Arrange
    strict = Masker(MaskingConfig(strict=True))
    samples = {
        '192.168.1.10': '<IP>',
        'AA:BB:CC:DD:EE:FF': '<MAC>',
        'a' * 40: '<HEX_SECRET>',
        '123456789': '<LONG_DIGITS>',
    }

    # Act + Assert
    for raw, expected in samples.items():
        assert masker.mask(raw) == raw
        assert strict.mask(raw) == expected


def test_disabled_tags_remove_only_selected_rules() -> None:
    """Отключённый тег не маскирует свой тип, остальные правила работают."""
    # Arrange
    config = MaskingConfig(disabled_tags=frozenset({'DATE', 'PHONE'}))
    restricted = Masker(config)

    # Act + Assert
    assert 'DATE' not in restricted.tags
    assert 'PHONE' not in restricted.tags
    assert restricted.mask('2026-12-15') == '2026-12-15'
    assert restricted.mask('+7 (999) 123-45-67') == '+7 (999) 123-45-67'
    assert restricted.mask('ivan@example.com') == '<EMAIL>'


def test_placeholders_are_idempotent(masker: Masker) -> None:
    """Повторное маскирование не портит уже подставленные заглушки."""
    # Arrange
    raw = 'ivan@example.com 4111 1111 1111 1111 postgresql://user:pass@host/db'

    # Act
    once = masker.mask(raw)
    twice = masker.mask(once)

    # Assert
    assert once == '<EMAIL> <CARD> postgresql://<CREDENTIALS>@host/db'
    assert twice == once
    assert masker.mask('<EMAIL> <CARD> <SECRET>') == '<EMAIL> <CARD> <SECRET>'


def test_public_mask_data_uses_default_config() -> None:
    """Публичная функция маскирования применяет конфиг по умолчанию."""
    masked = mask_data({'password': 'hunter2', 'email': 'ivan@example.com'})
    assert masked == {'password': '<SECRET>', 'email': '<EMAIL>'}


def test_local_allows_relaxed_options_but_prod_rejects_them() -> None:
    """Локально можно отключить проход по ключам, в production — запрещено."""
    # Arrange
    local = MaskingConfig(key_aware=False, disabled_tags=frozenset({'DATE'}))

    # Act + Assert
    local.check_invariants()
    with pytest.raises(ValueError, match='key_aware=False запрещён в production'):
        MaskingConfig(app_env=Environment.PROD, key_aware=False)
    with pytest.raises(ValueError, match='нельзя отключать правила маскирования'):
        MaskingConfig(app_env=Environment.PROD, disabled_tags=frozenset({'EMAIL'}))


def test_prod_config_passes_invariants() -> None:
    """Production-конфиг с полным набором правил проходит проверку."""
    config = MaskingConfig(app_env=Environment.PROD)
    config.check_invariants()
    assert config.key_aware is True
    assert config.disabled_tags == frozenset()


def test_invariants_reject_bad_card_bounds_and_placeholder() -> None:
    """Противоречивые границы карты и заглушка без формата отвергаются."""
    with pytest.raises(ValueError, match='card_min_digits'):
        MaskingConfig(card_min_digits=20, card_max_digits=13)
    with pytest.raises(ValueError, match='должен иметь вид'):
        MaskingConfig(secret_placeholder='SECRET')  # noqa: S106 - тестовая заглушка без формата
