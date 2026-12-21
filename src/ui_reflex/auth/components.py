"""Одна auth-карточка с режимами login / register / forgot / reset.

Почему карточка, а не маршруты: `/` по контракту продукта — либо вход, либо
workspace, а `?next=` должен работать во всех режимах. Переключение режима —
клиентское событие `PrincipalState.open_auth_mode`, поэтому запрошенный путь не
теряется. Подписи приходят из каталога `i18n`: режим и ошибки видны на языке
аккаунта, а аноним получает RU.

Ссылку «Зарегистрироваться» скрывает `registration_available`, но решение
принимает сервер: флаг `SISYPHUS_REGISTRATION_ENABLED` проверяется в HTTP-роуте.
"""

from __future__ import annotations

from typing import Any, Literal

import reflex as rx

from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.design.headings import page_title
from src.ui_reflex.design.layout import BORDERS, BRAND, LAYOUT, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import ELEVATION, TOKENS
from src.ui_reflex.i18n import t

__all__ = ['auth_page']

_ERROR_STYLE: dict[str, str] = {
    'display': 'none',
    'color': TOKENS.danger_text,
    'font_size': TYPE.body,
    'text_align': 'center',
}

_NOTICE_STYLE: dict[str, str] = {
    'display': 'none',
    'color': TOKENS.text_muted,
    'font_size': TYPE.body,
    'text_align': 'center',
}


def _error_slot(element_id: str) -> rx.Component:
    """Пустой узел, в который JS пишет текст ошибки после fetch."""
    component: rx.Component = rx.el.div(id=element_id, style=_ERROR_STYLE, role='alert', aria_live='assertive')
    return component


def _notice_slot() -> rx.Component:
    """Узел для нейтрального уведомления («письмо отправлено»)."""
    component: rx.Component = rx.el.div(id='auth-notice', style=_NOTICE_STYLE, role='status', aria_live='polite')
    return component


def _state_error() -> rx.Component:
    """Ошибка локальной проверки из state; JS-слот пишет только ответ fetch.

    Отдельный узел, а не текст внутри `#login-error`: после fetch JS заменяет
    содержимое слота через `textContent`, и вложенный `rx.cond` был бы затёрт.
    """
    component: rx.Component = rx.cond(
        PrincipalState.login_error != '',
        rx.text(PrincipalState.login_error, font_size=TYPE.body, color=TOKENS.danger_text, role='alert'),
        rx.fragment(),
    )
    return component


def _field(
    name: str, label: Any, *, kind: Literal['text', 'password', 'email'] = 'text', autocomplete: str = ''
) -> rx.Component:
    """Поле формы с постоянной подписью и примером в placeholder'е.

    Placeholder сохраняет текущий текст: на него опираются E2E-сценарии входа, а
    постоянная подпись нужна, чтобы имя поля не исчезало после ввода значения.
    Граница и placeholder берутся из токенов: Radix-серый даёт 1.57:1 на границе
    и 3.80:1 на placeholder, а поле — единственный признак контрола.
    """
    field_id = f'auth-field-{name}'
    component: rx.Component = rx.vstack(
        rx.el.label(
            label,
            html_for=field_id,
            color=TOKENS.text_secondary,
            font_size=TYPE.body_sm,
            weight='medium',
        ),
        rx.input(
            id=field_id,
            name=name,
            type=kind,
            placeholder=label,
            aria_label=label,
            auto_complete=autocomplete or None,
            border=f'{BORDERS.hairline} solid {TOKENS.border_control}',
            style={'::placeholder': {'color': TOKENS.text_placeholder}},
            width='100%',
        ),
        spacing='1',
        align_items='start',
        width='100%',
    )
    return component


def _submit(label: Any) -> rx.Component:
    """Кнопка отправки текущего режима."""
    component: rx.Component = rx.button(label, type='submit', width='100%')
    return component


def _mode_link(label: Any, mode: str) -> rx.Component:
    """Текстовая ссылка переключения режима без смены URL."""
    component: rx.Component = rx.link(
        label,
        on_click=PrincipalState.open_auth_mode(mode),
        font_size=TYPE.body,
        color=TOKENS.text_muted,
        cursor='pointer',
    )
    return component


def _login_form() -> rx.Component:
    """Вход: логин, пароль и переходы к восстановлению/регистрации."""
    component: rx.Component = rx.vstack(
        rx.form(
            rx.vstack(
                _field('username', t('auth.username'), autocomplete='username'),
                _field('password', t('auth.password'), kind='password', autocomplete='current-password'),
                _submit(t('auth.submit_login')),
                spacing='3',
                width='100%',
            ),
            on_submit=PrincipalState.login,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            reset_on_submit=False,
            width='100%',
        ),
        _error_slot('login-error'),
        _state_error(),
        _notice_slot(),
        rx.hstack(
            _mode_link(t('auth.to_forgot'), 'forgot'),
            rx.cond(
                PrincipalState.registration_available,
                _mode_link(t('auth.to_register'), 'register'),
                rx.fragment(),
            ),
            spacing='3',
            justify='center',
            width='100%',
        ),
        spacing='3',
        width='100%',
    )

    return component


def _register_form() -> rx.Component:
    """Регистрация: логин, необязательный email и пароль с подтверждением."""
    component: rx.Component = rx.vstack(
        rx.form(
            rx.vstack(
                _field('username', t('auth.username'), autocomplete='username'),
                _field('email', t('auth.email_optional'), kind='email', autocomplete='email'),
                _field('password', t('auth.password'), kind='password', autocomplete='new-password'),
                _field('password_confirm', t('auth.password_confirm'), kind='password', autocomplete='new-password'),
                _submit(t('auth.submit_register')),
                spacing='3',
                width='100%',
            ),
            on_submit=PrincipalState.register,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            reset_on_submit=False,
            width='100%',
        ),
        rx.text(t('auth.password_rule'), font_size=TYPE.meta, color=TOKENS.text_muted),
        _error_slot('login-error'),
        _state_error(),
        rx.hstack(_mode_link(t('auth.have_account'), 'login'), spacing='3', justify='center', width='100%'),
        spacing='3',
        width='100%',
    )

    return component


def _forgot_form() -> rx.Component:
    """Запрос ссылки: ответ одинаков для существующего и несуществующего аккаунта."""
    component: rx.Component = rx.vstack(
        rx.form(
            rx.vstack(
                _field('identifier', t('auth.identifier'), autocomplete='username'),
                _submit(t('auth.submit_forgot')),
                spacing='3',
                width='100%',
            ),
            on_submit=PrincipalState.request_reset,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
            reset_on_submit=False,
            width='100%',
        ),
        rx.text(
            t('auth.forgot_hint'),
            font_size=TYPE.meta,
            color=TOKENS.text_muted,
        ),
        _error_slot('login-error'),
        _state_error(),
        _notice_slot(),
        rx.hstack(_mode_link(t('auth.back_to_login'), 'login'), spacing='3', justify='center', width='100%'),
        spacing='3',
        width='100%',
    )

    return component


def _reset_form() -> rx.Component:
    """Смена пароля по токену из письма; без токена форма не имеет смысла."""
    component: rx.Component = rx.cond(
        PrincipalState.has_reset_ticket,
        rx.vstack(
            rx.form(
                rx.vstack(
                    _field('password', t('auth.new_password'), kind='password', autocomplete='new-password'),
                    _field(
                        'password_confirm', t('auth.password_confirm'), kind='password', autocomplete='new-password'
                    ),
                    _submit(t('auth.submit_reset')),
                    spacing='3',
                    width='100%',
                ),
                on_submit=PrincipalState.submit_reset,  # ty: ignore[invalid-argument-type]  # Reflex не принимает Optional form_data
                reset_on_submit=False,
                width='100%',
            ),
            rx.text(
                t('auth.reset_hint'),
                font_size=TYPE.meta,
                color=TOKENS.text_muted,
            ),
            _error_slot('login-error'),
            _state_error(),
            rx.hstack(_mode_link(t('auth.back_to_login'), 'login'), spacing='3', justify='center', width='100%'),
            spacing='3',
            width='100%',
        ),
        rx.vstack(
            rx.text(
                t('auth.reset_link_invalid'),
                font_size=TYPE.body,
                color=TOKENS.danger_text,
                role='alert',
            ),
            rx.hstack(_mode_link(t('auth.request_new_link'), 'forgot'), spacing='3', justify='center', width='100%'),
            spacing='3',
            width='100%',
        ),
    )

    return component


def _subtitle() -> rx.Component:
    """Подзаголовок зависит от режима, но остаётся одной строкой."""
    component: rx.Component = rx.match(
        PrincipalState.auth_mode,
        ('register', rx.text(t('auth.subtitle_register'), font_size=TYPE.body, color=TOKENS.text_muted)),
        ('forgot', rx.text(t('auth.subtitle_forgot'), font_size=TYPE.body, color=TOKENS.text_muted)),
        ('reset', rx.text(t('auth.subtitle_reset'), font_size=TYPE.body, color=TOKENS.text_muted)),
        rx.text(t('auth.title'), font_size=TYPE.body, color=TOKENS.text_muted),
    )
    return component


def auth_page() -> rx.Component:
    """Отдать страницу входа/регистрации/восстановления одной карточкой."""
    component: rx.Component = rx.box(
        rx.center(
            rx.card(
                rx.vstack(
                    page_title(BRAND.name),
                    _subtitle(),
                    rx.match(
                        PrincipalState.auth_mode,
                        ('register', _register_form()),
                        ('forgot', _forgot_form()),
                        ('reset', _reset_form()),
                        _login_form(),
                    ),
                    spacing='4',
                    width='100%',
                ),
                width=LAYOUT.auth_card_width,
                # Карточка — читаемая плоскость на холсте: без своего тона и
                # радиуса она сливалась со страницей (1.000).
                background=TOKENS.surface_card,
                border_radius=RADII.card,
                box_shadow=ELEVATION.card,
                padding=SPACE.gap_lg,
            ),
            width='100%',
            min_height=LAYOUT.auth_min_height,
        ),
        width='100%',
        min_height='100dvh',
        display='flex',
        align_items='center',
        background=TOKENS.surface_page,
    )
    return component
