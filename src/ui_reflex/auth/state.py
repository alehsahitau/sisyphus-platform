"""Базовый principal UI: HttpOnly-сессия и допуск по роли.

Токен сессии не попадает в JS: его выдаёт HTTP-роут
через `Set-Cookie; HttpOnly`, а состояние читает cookie из handshake
(`self.router.headers.cookie`). После login/logout браузер перезагружает страницу,
поэтому новый handshake приносит актуальный cookie. Это принципиально: `rx.Cookie`
синхронизируется через state-дельты и читается из JS, то есть для credential не
годится.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.identity.password_reset import safe_next_path
from src.application.identity.user_locale import DEFAULT_LOCALE, normalize_locale
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.routes import read_session_cookie
from src.ui_reflex.design.layout import UI
from src.ui_reflex.i18n.catalog import catalog_for, resolve
from src.ui_reflex.i18n.state import I18nState

if TYPE_CHECKING:
    from src.application.shared.dto import AuthenticatedSessionDTO

_log = get_logger(__name__)

#: Окно, в котором сессия считается подтверждённой без обращения к БД.
#: Оно же — гарантированная задержка отзыва: logout в другой вкладке
#: перестаёт давать доступ к данным не позже чем через это время.
SESSION_RECHECK_SECONDS = 5.0

#: Сколько терпим недоступную БД, прежде чем закрыть доступ (fail-closed).
SESSION_STALE_LIMIT_SECONDS = 60.0

#: Верхняя граница кэша подтверждённых сессий (защита от роста памяти).
_MAX_CHECK_ENTRIES = 1024

#: Последнее успешное подтверждение: `sha256(token) -> (monotonic, user_id)`.
#: Ключ — хеш, а не сам токен: модульный кэш не должен хранить credential.
_SESSION_CHECKS: dict[str, tuple[float, str]] = {}

#: Вход выполняет HTTP-роут: пароль уходит в JSON-body, токен возвращается только
#: заголовком `Set-Cookie`. Ошибку показываем в узле `#login-error`, чтобы не
#: тащить текст обратно через state. `__NEXT__` сохраняет запрошенный путь.
_LOGIN_SCRIPT = """
(async () => {
  let response;
  try {
    response = await fetch('/auth/login', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-Sisyphus-CSRF': '1'},
      body: __BODY__,
    });
  } catch (error) {
    response = null;
  }
  if (response && response.ok) {
    if (__NEXT__) {
      window.location.assign(__NEXT__);
    } else {
      window.location.reload();
    }
    return;
  }
  let message = __FALLBACK__;
  try {
    const data = response ? await response.json() : null;
    if (data && data.code && __ERRORS__[data.code]) { message = __ERRORS__[data.code]; }
    else if (data && data.message) { message = data.message; }
  } catch (error) {}
  const target = document.getElementById('login-error');
  if (target) {
    target.textContent = message;
    target.style.display = 'block';
  }
})();
"""

#: Регистрация: тот же контракт, что вход, но тело содержит необязательный email.
_REGISTER_SCRIPT = """
(async () => {
  let response;
  try {
    response = await fetch('/auth/register', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-Sisyphus-CSRF': '1'},
      body: __BODY__,
    });
  } catch (error) {
    response = null;
  }
  if (response && response.ok) {
    if (__NEXT__) {
      window.location.assign(__NEXT__);
    } else {
      window.location.reload();
    }
    return;
  }
  let message = __FALLBACK__;
  try {
    const data = response ? await response.json() : null;
    if (data && data.code && __ERRORS__[data.code]) { message = __ERRORS__[data.code]; }
    else if (data && data.message) { message = data.message; }
  } catch (error) {}
  const target = document.getElementById('login-error');
  if (target) {
    target.textContent = message;
    target.style.display = 'block';
  }
})();
"""

#: Запрос восстановления: ответ одинаков для любого аккаунта. На стенде без
#: почты сервер возвращает `dev_reset_url`; переход по ней сразу открывает reset.
_RESET_REQUEST_SCRIPT = """
(async () => {
  let response;
  try {
    response = await fetch('/auth/forgot', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-Sisyphus-CSRF': '1'},
      body: __BODY__,
    });
  } catch (error) {
    response = null;
  }
  if (response && response.ok) {
    let data = {};
    try { data = await response.json(); } catch (error) {}
    if (data && data.dev_reset_url) {
      window.location.assign(data.dev_reset_url);
      return;
    }
    const notice = document.getElementById('auth-notice');
    if (notice) {
      notice.textContent = __NOTICE__;
      notice.style.display = 'block';
    }
    return;
  }
  let message = __FALLBACK__;
  try {
    const data = response ? await response.json() : null;
    if (data && data.code && __ERRORS__[data.code]) { message = __ERRORS__[data.code]; }
    else if (data && data.message) { message = data.message; }
  } catch (error) {}
  const target = document.getElementById('login-error');
  if (target) {
    target.textContent = message;
    target.style.display = 'block';
  }
})();
"""

#: Смена пароля: сервер отзывает все сессии, поэтому после успеха снова вход.
_SET_NEW_CREDENTIAL_SCRIPT = """
(async () => {
  let response;
  try {
    response = await fetch('/auth/reset', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-Sisyphus-CSRF': '1'},
      body: __BODY__,
    });
  } catch (error) {
    response = null;
  }
  if (response && response.ok) {
    if (__NEXT__) {
      window.location.assign(__NEXT__);
    } else {
      window.location.reload();
    }
    return;
  }
  let message = __FALLBACK__;
  try {
    const data = response ? await response.json() : null;
    if (data && data.code && __ERRORS__[data.code]) { message = __ERRORS__[data.code]; }
    else if (data && data.message) { message = data.message; }
  } catch (error) {}
  const target = document.getElementById('login-error');
  if (target) {
    target.textContent = message;
    target.style.display = 'block';
  }
})();
"""

#: Выход отзывает сессию на сервере и удаляет HttpOnly-cookie, затем reload.
_LOGOUT_SCRIPT = """
(async () => {
  let response;
  try {
    response = await fetch('/auth/logout', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {'X-Sisyphus-CSRF': '1'},
    });
  } catch (error) {
    response = null;
  }
  if (response && response.ok) {
    window.location.reload();
    return;
  }
  // Молчаливый reload оставил бы пользователя залогиненным без объяснения.
  const target = document.getElementById('logout-error');
  if (target) {
    target.textContent = __FALLBACK__;
    target.style.display = 'block';
  }
})();
"""


#: Допустимые режимы auth-карточки. Одна карточка вместо маршрутов: `/` остаётся
#: «вход или workspace», а `?next=` работает во всех режимах.
AUTH_MODES: frozenset[str] = frozenset({'login', 'register', 'forgot', 'reset'})


def reset_session_checks() -> None:
    """Очистить кэш подтверждений (тесты и смена конфигурации)."""
    _SESSION_CHECKS.clear()


def _token_key(token: str) -> str:
    """Хеш opaque-токена для ключа кэша."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _monotonic() -> float:
    """Монотонное время (подменяется в тестах, чтобы не трогать `time` глобально)."""
    return time.monotonic()


def _prune_checks(now: float) -> None:
    """Не дать кэшу расти неограниченно при массовых сессиях."""
    if len(_SESSION_CHECKS) <= _MAX_CHECK_ENTRIES:
        return
    stale = [key for key, (checked, _) in _SESSION_CHECKS.items() if now - checked > SESSION_STALE_LIMIT_SECONDS]
    for key in stale:
        _SESSION_CHECKS.pop(key, None)
    if len(_SESSION_CHECKS) > _MAX_CHECK_ENTRIES:
        _SESSION_CHECKS.clear()


@dataclass(frozen=True, slots=True)
class SessionConfirmation:
    """Итог подтверждения сессии на сервере.

    Attributes:
        status: `ok` — сессия действительна; `revoked` — отозвана/истекла либо
            подтвердить не удаётся дольше `SESSION_STALE_LIMIT_SECONDS`;
            `unverified` — БД недоступна, но последнее подтверждение свежее.
        user_id: Подтверждённый владелец (пусто, если подтвердить не удалось).
        principal: Свежий DTO при реальном обращении к БД; `None` при попадании в кэш.
    """

    status: str
    user_id: str = ''
    principal: AuthenticatedSessionDTO | None = None


async def confirm_session(auth_service: Any, token: str) -> SessionConfirmation:
    """Подтвердить opaque-токен с кэшем на `SESSION_RECHECK_SECONDS`.

    Функция не трогает состояние Reflex: ею пользуются и event-обработчики
    (`PrincipalState.ensure_valid`), и background-polling журнала
    (`chat.follow._ChatFollowPort`), где доступ к substate вне event-контекста
    недоступен.

    Args:
        auth_service: Сервис сессий (`SessionAuthService`).
        token: Opaque-токен из cookie.

    Returns:
        `SessionConfirmation` с одним из статусов `ok` / `revoked` / `unverified`.
    """
    if not token:
        return SessionConfirmation('revoked')
    key = _token_key(token)
    now = _monotonic()
    cached = _SESSION_CHECKS.get(key)
    if cached is not None and now - cached[0] < SESSION_RECHECK_SECONDS:
        return SessionConfirmation('ok', user_id=cached[1])
    try:
        principal = await auth_service.resolve(token)
    except Exception as exc:  # noqa: BLE001 - сбой БД не равен отзыву сессии
        _log.warning('auth: сессия не перепроверена', extra={'error_type': type(exc).__name__})
        # Не подтверждать вечно: после stale-limit доступ закрывается, иначе
        # недоступная БД стала бы бессрочным допуском.
        if cached is not None and now - cached[0] < SESSION_STALE_LIMIT_SECONDS:
            return SessionConfirmation('unverified', user_id=cached[1])
        if _SESSION_CHECKS.get(key) is cached:
            # Не удалять запись, которую параллельная проверка уже обновила.
            _SESSION_CHECKS.pop(key, None)
        return SessionConfirmation('revoked')
    if principal is None:
        if _SESSION_CHECKS.get(key) is cached:
            _SESSION_CHECKS.pop(key, None)
        return SessionConfirmation('revoked')
    _SESSION_CHECKS[key] = (now, principal.user_id)
    _prune_checks(now)
    return SessionConfirmation('ok', user_id=principal.user_id, principal=principal)


def _error_texts(locale: str) -> str:
    """Карта «машинный код → локализованный текст» для JS-ответов auth-роутов."""
    codes = {key[len('errors.') :]: text for key, text in catalog_for(locale).items() if key.startswith('errors.')}
    return json.dumps(codes, ensure_ascii=False)


def _auth_script(
    template: str,
    payload: dict[str, str],
    next_url: str,
    *,
    locale: str,
    fallback_key: str,
) -> str:
    """Подставить JSON-тело, безопасный `next` и локализованные тексты в JS.

    Двойная сериализация нужна потому, что тело само является строкой внутри JS.
    Карта кодов ошибок уходит в скрипт, чтобы сообщение сервера (`ApplicationError.code`)
    показывалось на языке интерфейса, а не только по-русски.
    """
    body_literal = json.dumps(json.dumps(payload, ensure_ascii=False))
    script = template.replace('__BODY__', body_literal).replace('__NEXT__', json.dumps(next_url))
    script = script.replace('__FALLBACK__', json.dumps(resolve(fallback_key, locale), ensure_ascii=False))
    script = script.replace('__ERRORS__', _error_texts(locale))
    return script.replace('__NOTICE__', json.dumps(resolve('auth.notice_reset_sent', locale), ensure_ascii=False))


class PrincipalState(rx.State):
    """Аутентифицированный пользователь, общий для workspace и чата."""

    user_id: str = ''
    username: str = ''
    #: Только отображение. Основание для допуска — `require_role`.
    role: str = 'user'
    #: Язык интерфейса из проверенной сессии; аноним и битая сессия видят RU.
    locale: str = DEFAULT_LOCALE
    #: Схема оформления из профиля; неизвестная или пустая — схема поставки.
    palette: str = UI.default_palette
    authenticated: bool = False
    #: Сессия проверена хотя бы раз. До этого `authenticated=False` означает
    #: «неизвестно», а не «аноним»: сервер пререндерит HTML без cookie-сессии.
    auth_checked: bool = False
    login_error: str = ''
    auth_notice: str = ''
    #: Режим карточки: `login` | `register` | `forgot` | `reset`.
    auth_mode: str = 'login'
    #: Есть ли токен из письма: UI не получает сам токен, только признак формы.
    has_reset_ticket: bool = False
    #: Одноразовый токен из письма; backend-only, потому что это credential.
    _reset_token: str = ''
    #: Запрошенный относительный путь для возврата после входа.
    next_url: str = ''
    #: Разрешена ли регистрация на этом стенде (ссылка скрывается, сервер проверяет сам).
    registration_available: bool = False
    #: Backend-only: роль из последней проверенной сессии (не из клиента).
    _role: str = ''
    #: Backend-only: opaque-токен из HttpOnly-cookie (в браузер не уходит).
    _token: str = ''

    @rx.var
    def avatar_initials(self) -> str:
        """Инициалы для аватара; без имени — явный placeholder, а не пустой круг."""
        return self.username.strip()[:2].upper() or '?'

    def _session_token(self) -> str:
        """Opaque-токен из handshake-cookie.

        Заголовки соединения фиксируются при подключении Socket.IO, поэтому cookie
        обновляется только после reload (его делают login/logout).
        """
        token = read_session_cookie(self.router.headers.cookie)
        if token:
            self._token = token
        return self._token

    @rx.event
    async def on_load(self) -> None:
        """Разрешить cookie-сессию и режим auth-карточки из URL."""
        self._apply_route_params()
        try:
            await self._load_session()
        finally:
            # Ранний выход (рантайм недоступен) тоже решение: boot-кадр обязан
            # смениться карточкой, иначе пользователь останется на скелетоне.
            self.auth_checked = True

    async def _load_session(self) -> None:
        """Поднять рантайм и прочитать principal; отказ показать в карточке."""
        try:
            container = get_app_container()
            await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
        except Exception as exc:  # noqa: BLE001 - UI показывает причину, а не падает
            _log.warning('auth: рантайм не инициализирован', extra={'error_type': type(exc).__name__})
            self.login_error = resolve('auth.error_runtime_unavailable', self.locale)
            return
        self.registration_available = container.register_user_use_case.enabled
        await self._resolve(container)
        await self._sync_locale()

    def _apply_route_params(self) -> None:
        """Прочитать `?mode=reset&token=...&next=...` один раз при загрузке.

        Режим `reset` без токена бессмысленен: карточка покажет форму ввода, а
        сервер всё равно отклонит пустой токен.
        """
        params = self.router.page.params
        mode = str(params.get('mode') or '').strip().lower()
        if mode in AUTH_MODES:
            self.auth_mode = mode
        route_token = str(params.get('token') or '')
        if route_token:
            self._reset_token = route_token
            self.has_reset_ticket = True
        self.next_url = safe_next_path(str(params.get('next') or ''))

    async def ensure_valid(self) -> str:
        """Подтвердить сессию на сервере и вернуть `user_id` либо пустую строку.

        Открытый WebSocket хранит снимок identity из handshake, поэтому
        `authenticated` сам по себе не доказывает, что сессия ещё жива. Здесь она
        перепроверяется в `app.sessions` не чаще раза в `SESSION_RECHECK_SECONDS`.

        Returns:
            `user_id` при действительной сессии; пустая строка — доступ закрыт,
            состояние очищено.
        """
        try:
            token = self._session_token()
            if not token:
                self._clear()
                return ''
            confirmation = await confirm_session(get_app_container().auth_service, token)
            if confirmation.principal is not None:
                self._apply(confirmation.principal)
                await self._sync_locale()
                return confirmation.principal.user_id
            if confirmation.status in {'ok', 'unverified'} and self.authenticated and self.user_id:
                if confirmation.user_id and confirmation.user_id != self.user_id:
                    # Токен принадлежит другому пользователю (смена логина в браузере).
                    self._clear()
                    await self._sync_locale()
                    return ''
                # Кэш (или короткий сбой БД) подтверждает того же пользователя.
                return self.user_id
            self._clear()
            await self._sync_locale()
            return ''
        finally:
            # Отказ и сбой — тоже проверка: интерфейс перестаёт показывать
            # boot-кадр и переходит к карточке входа.
            self.auth_checked = True

    async def require_role(self, *roles: str) -> str | None:
        """Допуск к операции по актуальной роли из сессии.

        Единственная точка авторизации по роли: `role` — публичный var для
        отображения, его значение не является основанием для допуска.

        Args:
            *roles: Разрешённые роли.

        Returns:
            `user_id` при допуске, иначе `None` (UI обрабатывает отказ на месте).
        """
        user_id = await self.ensure_valid()
        if not user_id or self._role not in roles:
            _log.info('auth: роль не допускает операцию', extra={'role': self._role or 'anonymous'})
            return None
        return user_id

    @rx.event
    def login(self, form_data: dict[str, str] | None = None) -> Any:
        """Отправить логин/пароль в HTTP-роут входа (`Set-Cookie; HttpOnly`)."""
        username = str((form_data or {}).get('username') or '').strip()
        password = str((form_data or {}).get('password') or '')
        if not username or not password:
            self.login_error = resolve('auth.error_credentials_required', self.locale)
            return None
        self.login_error = ''
        payload = {'username': username, 'password': password}
        return rx.call_script(
            _auth_script(
                _LOGIN_SCRIPT,
                payload,
                self.next_url,
                locale=self.locale,
                fallback_key='auth.error_login_failed',
            )
        )

    @rx.event
    def open_auth_mode(self, mode: str) -> None:
        """Переключить режим одной карточки без новых маршрутов."""
        if mode not in AUTH_MODES:
            return
        self.auth_mode = mode
        self.login_error = ''
        self.auth_notice = ''

    @rx.event
    def register(self, form_data: dict[str, str] | None = None) -> Any:
        """Отправить регистрацию в HTTP-роут; сервер сам проверяет флаг."""
        data = form_data or {}
        username = str(data.get('username') or '').strip()
        password = str(data.get('password') or '')
        confirm = str(data.get('password_confirm') or '')
        email = str(data.get('email') or '').strip()
        if not username or not password:
            self.login_error = resolve('auth.error_credentials_required', self.locale)
            return None
        if confirm and password != confirm:
            self.login_error = resolve('auth.error_password_mismatch', self.locale)
            return None
        self.login_error = ''
        payload = {'username': username, 'password': password}
        if email:
            payload['email'] = email
        return rx.call_script(
            _auth_script(
                _REGISTER_SCRIPT,
                payload,
                self.next_url,
                locale=self.locale,
                fallback_key='auth.error_register_failed',
            )
        )

    @rx.event
    def request_reset(self, form_data: dict[str, str] | None = None) -> Any:
        """Запросить ссылку восстановления; ответ не раскрывает аккаунт."""
        identifier = str((form_data or {}).get('identifier') or '').strip()
        if not identifier:
            self.login_error = resolve('auth.error_identifier_required', self.locale)
            return None
        self.login_error = ''
        payload = {'identifier': identifier, 'next': self.next_url}
        return rx.call_script(
            _auth_script(
                _RESET_REQUEST_SCRIPT,
                payload,
                self.next_url,
                locale=self.locale,
                fallback_key='auth.error_reset_request_failed',
            )
        )

    @rx.event
    def submit_reset(self, form_data: dict[str, str] | None = None) -> Any:
        """Сменить пароль по токену из URL; после успеха сервер отзывает сессии."""
        data = form_data or {}
        password = str(data.get('password') or '')
        confirm = str(data.get('password_confirm') or '')
        reset_value = str(data.get('token') or '').strip() or self._reset_token
        if not reset_value:
            self.login_error = resolve('auth.error_link_invalid', self.locale)
            return None
        if not password:
            self.login_error = resolve('auth.error_new_password_required', self.locale)
            return None
        if confirm and password != confirm:
            self.login_error = resolve('auth.error_password_mismatch', self.locale)
            return None
        self.login_error = ''
        payload = {'token': reset_value, 'password': password}
        return rx.call_script(
            _auth_script(
                _SET_NEW_CREDENTIAL_SCRIPT,
                payload,
                self.next_url,
                locale=self.locale,
                fallback_key='auth.error_reset_failed',
            )
        )

    @rx.event
    def logout(self) -> Any:
        """Отозвать сессию через HTTP-роут; состояние меняет только reload после успеха."""
        return rx.call_script(
            _auth_script(
                _LOGOUT_SCRIPT,
                {},
                '',
                locale=self.locale,
                fallback_key='auth.error_logout_failed',
            )
        )

    async def _resolve(self, container: Any) -> None:
        """Проверить текущий cookie-токен."""
        token = self._session_token()
        if not token:
            self._clear()
            return
        try:
            principal = await container.auth_service.resolve(token)
        except Exception as exc:  # noqa: BLE001 - битая сессия равна отсутствию сессии
            _log.warning('auth: сессия не проверена', extra={'error_type': type(exc).__name__})
            self._clear()
            return
        if principal is None:
            self._clear()
            return
        self._apply(principal)

    def _apply(self, principal: AuthenticatedSessionDTO) -> None:
        """Опубликовать проверенного principal."""
        self.user_id = principal.user_id
        self.username = principal.username
        self.role = principal.role
        self._role = principal.role
        self.locale = normalize_locale(principal.locale)
        # Значение проверяется по конфигурации: палитру могли удалить из поставки,
        # и тогда профиль не должен оставить интерфейс без цветов.
        stored = str(principal.palette or '').strip().lower()
        self.palette = stored if stored in UI.palettes else UI.default_palette
        self.authenticated = True

    async def _sync_locale(self) -> None:
        """Привести зеркало `I18nState` к языку подтверждённого principal.

        Вне event-контекста (юнит-тесты состояния) подсостояний нет: это не
        ошибка доступа, а отсутствие сессии рендера, поэтому отказ только
        фиксируется в лог и не ломает проверку сессии.
        """
        try:
            i18n = await self.get_state(I18nState)
        except Exception as exc:  # noqa: BLE001 - вне event-контекста зеркала нет
            _log.debug('auth: зеркало языка недоступно', extra={'error_type': type(exc).__name__})
            return
        i18n.apply_locale(self.locale)

    def _clear(self) -> None:
        """Сбросить principal, право доступа и серверный токен."""
        if self._token:
            _SESSION_CHECKS.pop(_token_key(self._token), None)
        self._token = ''
        self.user_id = ''
        self.username = ''
        self.role = 'user'
        self._role = ''
        self.locale = DEFAULT_LOCALE
        self.palette = UI.default_palette
        self.authenticated = False
        self.login_error = ''
