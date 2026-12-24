"""Настройки голосового ввода (префикс `SPEECH_`).

Распознавание речи — локальное и без внешних сервисов: `faster-whisper` на
CTranslate2, `int8` на CPU. Это осознанный выбор для стенда без GPU: модель
`small` в int8 занимает ~500 MB и распознаёт короткую фразу за секунды, а
`medium`/`large` на четырёх ядрах дают паузу, которую пользователь читает как
«зависло».

`cpu_threads` ограничен физическими ядрами, а не потоками: Hyper-Threading
даёт выигрыш меньше, чем конкуренция с остальными задачами UI и worker.
`language='ru'` фиксирует язык: автоопределение на короткой фразе ошибается и
переводит русскую речь в латиницу.
"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field, field_validator

from src.infrastructure.config.app_config import BaseAppConfig

#: Устройство инференса: CPU стенда или CUDA, если она есть.
SpeechDevice = Literal['cpu', 'cuda', 'auto']

#: Типы вычислений CTranslate2: `int8` на CPU, `float16` только на GPU.
COMPUTE_TYPES: frozenset[str] = frozenset({'int8', 'int8_float32', 'float32', 'float16'})

#: Предел длины кода языка: `en-US` — самый длинный поддерживаемый формат.
MAX_LANGUAGE_CODE_LEN: int = 5

#: MIME-типы записи браузера → расширение контейнера для PyAV.
AUDIO_MIME_SUFFIXES: dict[str, str] = {
    'audio/webm': 'webm',
    'audio/ogg': 'ogg',
    'audio/mp4': 'mp4',
    'audio/mpeg': 'mp3',
    'audio/wav': 'wav',
    'audio/x-wav': 'wav',
}

#: Предпочитаемый формат MediaRecorder; браузер выбирает его при поддержке.
PREFERRED_RECORDING_MIME = 'audio/webm;codecs=opus'

#: Запасной MIME, если MediaRecorder не сообщил тип blob.
DEFAULT_RECORDING_MIME = 'audio/webm'


class SpeechConfig(BaseAppConfig):
    """Параметры локального распознавания речи (`SPEECH_*` и дефолты класса).

    TOML-файла нет (`config_files = ()`): стенд правит значения через env, а
    поставка использует дефолты класса.

    Attributes:
        enabled: Включает маршрут распознавания; выключенный отвечает 503.
        model: Размер модели Whisper (`tiny`/`base`/`small`/`medium`/`large-v3`).
        device: Устройство инференса; `auto` выбирает CUDA, если доступна.
        compute_type: Точность вычислений CTranslate2.
        cpu_threads: Число потоков CPU: не больше физических ядер.
        num_workers: Параллельные декодировщики; на CPU держим один.
        beam_size: Ширина поиска; `1` (жадный) заметно быстрее на CPU.
        vad_filter: Отсечение тишины: короткая фраза распознаётся точнее.
        language: Код языка записи; пустая строка — автоопределение.
        max_audio_bytes: Предел размера загружаемой записи.
        max_audio_seconds: Предел длительности записи.
        download_root: Каталог весов модели; пустая строка — кэш HuggingFace.
        local_files_only: Запретить скачивание весов (офлайн-стенд).
    """

    model_config = BaseAppConfig.build_config(env_prefix='SPEECH_')
    config_files: ClassVar[tuple[str, ...]] = ()

    enabled: bool = True
    model: str = 'small'
    device: SpeechDevice = 'cpu'
    compute_type: str = 'int8'
    cpu_threads: int = Field(default=4, ge=1, le=32)
    num_workers: int = Field(default=1, ge=1, le=4)
    beam_size: int = Field(default=1, ge=1, le=5)
    vad_filter: bool = True
    language: str = 'ru'
    max_audio_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    max_audio_seconds: float = Field(default=120.0, gt=0, le=600)
    download_root: str = ''
    local_files_only: bool = False

    @field_validator('compute_type')
    @classmethod
    def _known_compute_type(cls, value: str) -> str:
        """Отклонить опечатку: CTranslate2 отвечает невнятной ошибкой загрузки."""
        if value not in COMPUTE_TYPES:
            raise ValueError(f'compute_type должен быть одним из {sorted(COMPUTE_TYPES)}')
        return value

    def check_invariants(self) -> None:
        """`float16` требует GPU, а `language` — код языка или автоопределение.

        Raises:
            ValueError: Полуточность на CPU и непустой язык не из двух букв.
        """
        if self.device == 'cpu' and self.compute_type == 'float16':
            raise ValueError('compute_type=float16 требует device=cuda: CPU не поддерживает полуточность')
        if self.language and (
            len(self.language) > MAX_LANGUAGE_CODE_LEN or not self.language.replace('-', '').isalpha()
        ):
            raise ValueError('language должен быть кодом языка (ru, en, en-US) или пустой строкой')
