"""Локальное распознавание речи (faster-whisper на CTranslate2)."""

from src.application.errors import SpeechRejectedError, SpeechUnavailableError
from src.infrastructure.speech.transcriber import WhisperTranscriber

__all__ = ['SpeechRejectedError', 'SpeechUnavailableError', 'WhisperTranscriber']
