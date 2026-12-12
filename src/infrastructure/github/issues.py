"""GitHub Issues через PAT: минимальный адаптер для обращений поддержки."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from src.application.support.ports import IssuePublishError, IssueRef
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ['GitHubIssuesClient']

_log = get_logger(__name__)

#: Заголовок, который не должен попасть в лог или исключение.
_API_VERSION = '2022-11-28'

#: Коды HTTP, которые adapter различает по смыслу.
_HTTP_BAD_REQUEST = 400
_HTTP_UNAUTHORIZED = 401
_HTTP_FORBIDDEN = 403
_HTTP_NOT_FOUND = 404
_HTTP_UNPROCESSABLE = 422
_HTTP_TOO_MANY = 429
_HTTP_SERVER_ERROR = 500


class GitHubIssuesClient:
    """Создаёт issue в одном разрешённом репозитории; токен живёт только в памяти."""

    def __init__(
        self,
        *,
        token: str,
        repo: str,
        api_url: str,
        timeout_sec: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Собрать клиент.

        Args:
            token: PAT с правом Issues: write только на этот репозиторий.
            repo: `owner/name` из конфигурации.
            api_url: База GitHub API (публичный GitHub или Enterprise).
            timeout_sec: Таймаут HTTP-запроса.
            transport: Тестовый транспорт; в production не задаётся.
        """
        if not token:
            raise ValueError('GitHub token не задан')
        self._token = token
        self._repo = repo
        self._api_url = api_url.rstrip('/')
        self._timeout = timeout_sec
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        """Клиент с заголовками API; токен не логируется."""
        return httpx.AsyncClient(
            base_url=self._api_url,
            timeout=self._timeout,
            transport=self._transport,
            headers={
                'Authorization': f'Bearer {self._token}',
                'Accept': 'application/vnd.github+json',
                'X-GitHub-Api-Version': _API_VERSION,
                'User-Agent': 'sisyphus-support',
            },
        )

    async def create_issue(self, *, title: str, body: str, labels: tuple[str, ...]) -> IssueRef:
        """Создать issue; таймаут считается неизвестным исходом, а не поводом для повтора."""
        try:
            async with self._client() as client:
                response = await client.post(
                    f'/repos/{self._repo}/issues',
                    json={'title': title, 'body': body, 'labels': list(labels)},
                )
        except httpx.TimeoutException as exc:
            _log.warning('github: таймаут создания issue', extra={'repo': self._repo, 'error_type': type(exc).__name__})
            raise IssuePublishError(
                code='unknown_outcome',
                message='GitHub не подтвердил создание обращения. Проверьте репозиторий перед повтором.',
            ) from exc
        except httpx.RequestError as exc:
            _log.warning('github: сеть недоступна', extra={'repo': self._repo, 'error_type': type(exc).__name__})
            raise IssuePublishError(
                code='source_unavailable',
                message='GitHub недоступен. Повторите позже.',
                retryable=True,
            ) from exc
        if response.status_code >= _HTTP_BAD_REQUEST:
            raise self._error_for(response, action='create_issue')
        data = response.json()
        return _issue_ref(data)

    async def find_issue(self, *, marker: str) -> IssueRef | None:
        """Найти issue по маркеру в теле для сверки неизвестного исхода."""
        query = f'repo:{self._repo} in:body "{marker}"'
        try:
            async with self._client() as client:
                response = await client.get('/search/issues', params={'q': query, 'per_page': 1})
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            _log.warning(
                'github: поиск issue не выполнен', extra={'repo': self._repo, 'error_type': type(exc).__name__}
            )
            raise IssuePublishError(
                code='source_unavailable',
                message='Не удалось проверить создание обращения. Повторите позже.',
                retryable=True,
            ) from exc
        if response.status_code >= _HTTP_BAD_REQUEST:
            raise self._error_for(response, action='find_issue')
        items = response.json().get('items') or []
        return _issue_ref(items[0]) if items else None

    def _error_for(self, response: httpx.Response, *, action: str) -> IssuePublishError:  # noqa: PLR0911 - маппинг HTTP
        """Перевести HTTP-отказ в типизированный код без тела ответа и токена."""
        status = response.status_code
        _log.warning(
            'github: запрос отклонён',
            extra={'repo': self._repo, 'action': action, 'status': status},
        )
        if status == _HTTP_UNAUTHORIZED:
            return IssuePublishError(code='forbidden', message='GitHub отклонил токен.')
        if status == _HTTP_FORBIDDEN:
            if response.headers.get('X-RateLimit-Remaining') == '0':
                return IssuePublishError(
                    code='source_unavailable',
                    message='GitHub ограничил лимит запросов. Повторите позже.',
                    retryable=True,
                )
            return IssuePublishError(code='forbidden', message='GitHub отклонил доступ к репозиторию.')
        if status == _HTTP_NOT_FOUND:
            return IssuePublishError(code='not_found', message='Репозиторий или issue не найден.')
        if status == _HTTP_UNPROCESSABLE:
            return IssuePublishError(code='invalid_argument', message='GitHub отклонил параметры обращения.')
        if status == _HTTP_TOO_MANY or status >= _HTTP_SERVER_ERROR:
            return IssuePublishError(
                code='source_unavailable',
                message='GitHub временно недоступен. Повторите позже.',
                retryable=True,
            )
        return IssuePublishError(
            code='source_unavailable',
            message='GitHub вернул неожиданный отказ.',
            retryable=False,
        )


def _issue_ref(data: Mapping[str, Any]) -> IssueRef:
    """Разобрать ответ GitHub; отсутствие номера/ссылки — отказ адаптера."""
    number = int(data.get('number') or 0)
    url = str(data.get('html_url') or '')
    if number <= 0 or not url:
        raise IssuePublishError(code='internal', message='GitHub вернул неполный ответ.')
    return IssueRef(number=number, url=url)
