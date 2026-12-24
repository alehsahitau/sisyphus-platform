"""Настройки голосового ввода: пределы для CPU и валидация значений."""

from __future__ import annotations

import pytest

from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.speech import SpeechConfig


@pytest.fixture(autouse=True)
def _fresh_config() -> None:
    """Кэш конфига живёт на классе: без сброса env из теста не применился бы."""
    clear_config_cache()


def test_defaults_are_tuned_for_a_cpu_without_gpu() -> None:
    """`small` в int8 на четырёх потоках: короткая фраза без минут ожидания."""
    config = SpeechConfig()

    assert (config.model, config.device, config.compute_type) == ('small', 'cpu', 'int8')
    assert (config.cpu_threads, config.num_workers, config.beam_size) == (4, 1, 1)
    assert config.vad_filter is True
    assert config.language == 'ru'
    assert config.enabled is True


def test_float16_on_cpu_is_rejected() -> None:
    """Полуточность на CPU не поддерживается: ошибка видна при сборке конфига."""
    with pytest.raises(ValueError, match='float16'):
        SpeechConfig(device='cpu', compute_type='float16')


def test_unknown_compute_type_is_rejected() -> None:
    """Опечатка в типе вычислений не должна доходить до загрузки модели."""
    with pytest.raises(ValueError, match='compute_type'):
        SpeechConfig(compute_type='int4')


@pytest.mark.parametrize('language', ['ru-RU', 'en', ''])
def test_language_accepts_codes_and_autodetect(language: str) -> None:
    """Код языка или пустая строка (автоопределение) допустимы."""
    assert SpeechConfig(language=language).language == language


def test_language_rejects_free_text() -> None:
    """Свободный текст в языке — ошибка конфигурации, а не тихая подстановка."""
    with pytest.raises(ValueError, match='language'):
        SpeechConfig(language='русский язык')


def test_env_overrides_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Стенд меняет модель через env, не правя файл поставки."""
    monkeypatch.setenv('SPEECH_MODEL', 'base')
    monkeypatch.setenv('SPEECH_CPU_THREADS', '2')

    config = SpeechConfig.load()

    assert (config.model, config.cpu_threads) == ('base', 2)


def test_speech_config_has_no_toml_file() -> None:
    """Голосовой ввод настраивается env/дефолтами: отсутствие TOML зафиксировано."""
    assert SpeechConfig.config_files == ()
