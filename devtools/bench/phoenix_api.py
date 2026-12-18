"""Минимальный REST-клиент Phoenix datasets/experiments для devtools/bench."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['PhoenixApiError', 'PhoenixRestClient', 'dataset_info']

_HTTP_ERROR_MIN = 400
_READY_ATTEMPTS_BEFORE_COUNT_CHECK = 2


class PhoenixApiError(RuntimeError):
    """Ошибка REST API Phoenix с методом и путём без тела ответа."""


@dataclass(frozen=True, slots=True)
class DatasetInfo:
    """Краткая информация о dataset в Phoenix."""

    id: str
    name: str
    description: str
    example_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'example_count': self.example_count,
        }


def dataset_info(raw: dict[str, Any]) -> DatasetInfo:
    """Привести ответ Phoenix к `DatasetInfo`."""
    return DatasetInfo(
        id=str(raw.get('id') or ''),
        name=str(raw.get('name') or ''),
        description=str(raw.get('description') or ''),
        example_count=int(raw.get('example_count') or 0),
    )


class PhoenixRestClient:
    """Синхронный клиент Phoenix: datasets, experiments, runs, evaluations."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = '',
        timeout: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        """Создать клиент; тесты могут передать httpx-клиент с MockTransport."""
        headers = {'Accept': 'application/json'}
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'
        self._owns_client = client is None
        self._client = client or httpx.Client(base_url=base_url.rstrip('/'), timeout=timeout, headers=headers)
        if client is not None and api_key:
            self._client.headers.update(headers)
        self._timeout = timeout

    @classmethod
    def from_config(cls) -> PhoenixRestClient:
        """Собрать клиент из штатного `PhoenixTracingConfig` (endpoint/key)."""
        from src.agent_core.agent_tracing.settings import PhoenixTracingConfig  # noqa: PLC0415 - конфиг берётся только при создании клиента

        cfg = PhoenixTracingConfig.load()
        api_key = cfg.api_key.get_secret_value() if cfg.api_key is not None else ''
        return cls(base_url=cfg.base_url, api_key=api_key, timeout=max(10.0, cfg.probe_timeout * 15))

    def close(self) -> None:
        """Закрыть собственный httpx-клиент."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> PhoenixRestClient:
        """Войти в контекст клиента."""
        return self

    def __exit__(self, *_: object) -> None:
        """Закрыть клиент при выходе из контекста."""
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise PhoenixApiError(f'Phoenix {method} {path}: {type(exc).__name__}') from exc
        if response.status_code >= _HTTP_ERROR_MIN:
            raise PhoenixApiError(f'Phoenix {method} {path}: HTTP {response.status_code}')
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._request(method, path, **kwargs)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise PhoenixApiError(f'Phoenix {method} {path}: некорректный JSON') from exc

    def _paginate(self, path: str, *, params: dict[str, Any] | None = None, limit: int = 100) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):
            query: dict[str, Any] = dict(params or {})
            query['limit'] = limit
            if cursor:
                query['cursor'] = cursor
            payload = self._json('GET', path, params=query) or {}
            data = payload.get('data') if isinstance(payload, dict) else []
            if isinstance(data, list):
                items.extend(item for item in data if isinstance(item, dict))
            next_cursor = payload.get('next_cursor') if isinstance(payload, dict) else None
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        return items

    def list_datasets(self) -> list[DatasetInfo]:
        """Список datasets Phoenix."""
        return [dataset_info(item) for item in self._paginate('/v1/datasets')]

    def find_dataset(self, name: str) -> DatasetInfo | None:
        """Найти dataset по точному имени."""
        for item in self.list_datasets():
            if item.name == name:
                return item
        return None

    def get_examples(self, dataset_id: str) -> list[dict[str, Any]]:
        """Примеры dataset (последняя версия)."""
        payload = self._json('GET', f'/v1/datasets/{dataset_id}/examples') or {}
        data = payload.get('data') if isinstance(payload, dict) else {}
        examples = data.get('examples') if isinstance(data, dict) else []
        return [item for item in examples if isinstance(item, dict)] if isinstance(examples, list) else []

    def upload_dataset(
        self,
        *,
        name: str,
        description: str,
        action: str,
        inputs: Sequence[dict[str, Any]],
        outputs: Sequence[dict[str, Any]],
        metadata: Sequence[dict[str, Any]],
        example_ids: Sequence[str],
    ) -> DatasetInfo:
        """Создать/обновить dataset и вернуть его актуальную запись."""
        payload: dict[str, Any] = {
            'action': action,
            'name': name,
            'description': description,
            'inputs': list(inputs),
            'outputs': list(outputs),
            'metadata': list(metadata),
            'example_ids': list(example_ids),
        }
        self._json('POST', '/v1/datasets/upload', json=payload)
        for attempt in range(10):
            found = self.find_dataset(name)
            if found is not None and (
                attempt >= _READY_ATTEMPTS_BEFORE_COUNT_CHECK or found.example_count == len(inputs)
            ):
                return found
            time.sleep(0.1)
        found = self.find_dataset(name)
        if found is None:
            raise PhoenixApiError('dataset не появился после upload')
        return found

    def delete_dataset(self, dataset_id: str) -> None:
        """Удалить dataset (используется тестами/очисткой)."""
        self._request('DELETE', f'/v1/datasets/{dataset_id}')

    def list_experiments(self, dataset_id: str) -> list[dict[str, Any]]:
        """Список экспериментов dataset."""
        return self._paginate(f'/v1/datasets/{dataset_id}/experiments')

    def delete_experiment(self, experiment_id: str) -> None:
        """Удалить эксперимент перед пересборкой."""
        self._request('DELETE', f'/v1/experiments/{experiment_id}')

    def create_experiment(
        self,
        *,
        dataset_id: str,
        name: str,
        description: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any]:
        """Создать эксперимент и вернуть его запись."""
        payload = (
            self._json(
                'POST',
                f'/v1/datasets/{dataset_id}/experiments',
                json={'name': name, 'description': description, 'metadata': metadata, 'repetitions': 1},
            )
            or {}
        )
        data = payload.get('data') if isinstance(payload, dict) else {}
        if not isinstance(data, dict) or not data.get('id'):
            raise PhoenixApiError('create_experiment не вернул id')
        return data

    def create_experiment_run(
        self,
        *,
        experiment_id: str,
        dataset_example_id: str,
        output: dict[str, Any],
        start_time: str,
        end_time: str,
        error: str | None = None,
    ) -> str:
        """Создать run эксперимента и вернуть его id."""
        payload = (
            self._json(
                'POST',
                f'/v1/experiments/{experiment_id}/runs',
                json={
                    'dataset_example_id': dataset_example_id,
                    'output': output,
                    'repetition_number': 1,
                    'start_time': start_time,
                    'end_time': end_time,
                    'error': error,
                },
            )
            or {}
        )
        data = payload.get('data') if isinstance(payload, dict) else {}
        run_id = data.get('id') if isinstance(data, dict) else None
        if not run_id:
            raise PhoenixApiError('create_experiment_run не вернул id')
        return str(run_id)

    def upsert_evaluation(
        self,
        *,
        experiment_run_id: str,
        name: str,
        label: str,
        score: float | None,
        explanation: str,
        start_time: str,
        end_time: str,
    ) -> None:
        """Создать/обновить CODE-оценку run."""
        self._json(
            'POST',
            '/v1/experiment_evaluations',
            json={
                'experiment_run_id': experiment_run_id,
                'name': name,
                'annotator_kind': 'CODE',
                'start_time': start_time,
                'end_time': end_time,
                'result': {'label': label, 'score': score, 'explanation': explanation[:500]},
            },
        )
