"""Доменный контур безопасности: детерминированный сканер недоверенного текста."""

from src.domain.security.injection_scanner import (
    BLOCK_THRESHOLD,
    QUARANTINE_THRESHOLD,
    SEVERITY_WEIGHTS,
    Finding,
    ScanResult,
    Severity,
    Verdict,
    contains_secret,
    redact_secrets,
    sanitize_untrusted_text,
    scan_and_sanitize,
    scan_text,
)

__all__ = [
    'BLOCK_THRESHOLD',
    'QUARANTINE_THRESHOLD',
    'SEVERITY_WEIGHTS',
    'Finding',
    'ScanResult',
    'Severity',
    'Verdict',
    'contains_secret',
    'redact_secrets',
    'sanitize_untrusted_text',
    'scan_and_sanitize',
    'scan_text',
]
