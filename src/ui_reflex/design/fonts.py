"""Гарнитура интерфейса: один стек с кириллицей, моноширинный стек и кегль документа.

Гарнитура не задавалась вовсе, и браузер брал стек пользователя: на разных
ОС один и тот же текст получал разные начертания, а кириллица — разную ширину.
Стек начинается с `system-ui`, содержит `Segoe UI` (Windows) и запасные
семейства с полным кириллическим набором. `Inter` включается только если он
установлен, но не тянется из сети: офлайн-стенд не должен зависеть от CDN.
"""

from __future__ import annotations

from src.ui_reflex.design.tokens import VAR_PREFIX

__all__ = ['FONT_MONO', 'FONT_SANS', 'typography_css']

#: Системный стек с кириллицей; кавычки внутри CSS обязательны для имён с пробелом.
FONT_SANS = 'system-ui, "Segoe UI", Inter, Roboto, "Helvetica Neue", Arial, sans-serif'

#: Моноширинный стек для кода, хэшей и diff-строк.
FONT_MONO = 'monospace'


def typography_css() -> str:
    """Переопределить гарнитуру на узле Radix и объявить `--sis-font-sans`.

    Radix задаёт `font-family` на `.radix-themes`, поэтому правило `body` его не
    перекрывает. Удвоенный класс даёт специфичность выше и не зависит от порядка
    загрузки: тот же приём, что у заливки акцента. Кегль и интерлиньяж остаются
    на `body` (`app.style`), чтобы не отменять масштабирование Radix.

    Returns:
        CSS-правило для `<style>` в `<head>`.
    """
    declarations = (
        f'{VAR_PREFIX}font-sans:{FONT_SANS};--default-font-family:{FONT_SANS};font-family:var(--default-font-family);'
    )
    return '.radix-themes.radix-themes{' + declarations + '}'
