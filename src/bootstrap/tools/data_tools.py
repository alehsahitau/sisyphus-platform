"""Типизированные инструменты аналитика данных в sandbox.

Инструменты получает только субагент `data_analyst` (через `SubAgentSpec.tools`),
а не основные продуктовые агенты. Каждый вызов исполняет фиксированный runner
внутри sandbox-контейнера (`/workspace`, без сети); host-код передаёт только
base64-JSON с операцией и аргументами, поэтому пользовательские строки не
подставляются в shell. Результаты возвращаются единым envelope с
`provenance.trust_level='untrusted_data'` — данные файлов недоверенные.
"""

from __future__ import annotations

import posixpath
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.bootstrap.tools.sandbox_runner import (
    _ExecBackend,
    invoke_runner,
    normalize_workspace_path as _normalize_workspace_path,
    untrusted_envelope,
)
from src.bootstrap.tools.tool_envelope import fail_envelope
from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text

__all__ = [
    'ExportTableArgs',
    'InspectDatasetArgs',
    'QueryDatasetArgs',
    'RenderChartArgs',
    'build_data_analyst_tools',
]

_log = get_logger(__name__)
_RESULT_MARKER = '__SISYPHUS_DATA_RESULT__'
_MAX_PATH_CHARS = 260


class InspectDatasetArgs(BaseModel):
    """Аргументы `inspect_dataset`."""

    path: str = Field(
        min_length=1, max_length=_MAX_PATH_CHARS, description='Файл в /workspace: CSV/TSV/JSON/JSONL/Parquet/XLSX.'
    )
    sheet: str = Field(default='', max_length=80, description='Имя листа Excel; пусто — первый лист.')
    sample_rows: int = Field(default=5, ge=0, le=20, description='Сколько первых строк вернуть в примере (0..20).')


class QueryDatasetArgs(BaseModel):
    """Аргументы `query_dataset`."""

    path: str = Field(min_length=1, max_length=_MAX_PATH_CHARS, description='Файл данных в /workspace.')
    sql: str = Field(
        min_length=8,
        max_length=8000,
        description='Один read-only SQL-запрос SELECT/WITH к таблице `dataset` (DuckDB).',
    )
    sheet: str = Field(default='', max_length=80, description='Имя листа Excel; пусто — первый лист.')
    max_rows: int = Field(default=200, ge=1, le=500, description='Максимум строк результата (1..500).')


class RenderChartArgs(BaseModel):
    """Аргументы `render_chart`."""

    path: str = Field(min_length=1, max_length=_MAX_PATH_CHARS, description='Файл данных в /workspace.')
    output: str = Field(min_length=1, max_length=_MAX_PATH_CHARS, description='Путь PNG/SVG в /workspace.')
    chart_type: Literal['bar', 'line', 'hist', 'scatter'] = Field(default='bar', description='Тип графика.')
    x: str = Field(default='', max_length=120, description='Колонка оси X (для hist необязательно).')
    y: str = Field(default='', max_length=120, description='Колонка оси Y / значений.')
    sheet: str = Field(default='', max_length=80, description='Имя листа Excel; пусто — первый лист.')
    title: str = Field(default='', max_length=200, description='Заголовок графика.')
    max_rows: int = Field(default=5000, ge=1, le=20_000, description='Максимум строк для построения.')


class ExportTableArgs(BaseModel):
    """Аргументы `export_table`."""

    path: str = Field(min_length=1, max_length=_MAX_PATH_CHARS, description='Файл данных в /workspace.')
    output: str = Field(min_length=1, max_length=_MAX_PATH_CHARS, description='Путь результата в /workspace.')
    format: Literal['csv', 'xlsx', 'json'] = Field(default='csv', description='Формат выгрузки.')
    sheet: str = Field(default='', max_length=80, description='Имя листа исходного Excel; пусто — первый лист.')
    sql: str = Field(
        default='',
        max_length=8000,
        description='Необязательный SELECT/WITH к `dataset`; пусто — выгрузить все строки.',
    )


_RUNNER_SCRIPT = r"""
import base64
import json
import math
import os
import re
import sys
from pathlib import Path

MARKER = "__SISYPHUS_DATA_RESULT__"
MAX_INPUT_BYTES = 50 * 1024 * 1024


class ToolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def emit(ok, data=None, error_code="", message=""):
    payload = {"ok": bool(ok), "data": data or {}, "error_code": error_code, "message": message}
    print(MARKER + json.dumps(payload, ensure_ascii=False, default=str))


def jsonable(value):
    if value is None:
        return None
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(value, float):
        return None if math.isnan(value) or math.isinf(value) else value
    if isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return iso()
        except (ValueError, TypeError):
            pass
    return str(value)


def _workspace(raw):
    root = Path(str(raw or "/workspace")).resolve()
    return root


def _resolve_path(raw, workspace, *, for_output=False):
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        raise ToolError("invalid_argument", "путь не задан или некорректен")
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    if for_output:
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise ToolError("invalid_argument", "некорректный путь вывода") from exc
        if resolved.exists() and resolved.is_dir():
            raise ToolError("invalid_argument", "путь вывода указывает на каталог")
        if resolved != workspace and workspace not in resolved.parents:
            raise ToolError("invalid_argument", "запись разрешена только внутри /workspace")
        resolved.parent.mkdir(parents=True, exist_ok=True)
        return resolved
    try:
        resolved = candidate.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise ToolError("not_found", "файл не найден") from exc
    if resolved != workspace and workspace not in resolved.parents:
        raise ToolError("invalid_argument", "чтение разрешено только внутри /workspace")
    if not resolved.is_file():
        raise ToolError("not_found", "файл не найден")
    if resolved.stat().st_size > MAX_INPUT_BYTES:
        raise ToolError("invalid_argument", "файл больше 50 MB")
    return resolved


def _load_frame(path, sheet=""):
    import pandas as pd

    ext = path.suffix.lower()
    try:
        if ext in {".csv", ".tsv"}:
            return pd.read_csv(path, sep="\t" if ext == ".tsv" else ",")
        if ext in {".json", ".jsonl"}:
            return pd.read_json(path, lines=ext == ".jsonl")
        if ext == ".parquet":
            return pd.read_parquet(path)
        if ext in {".xlsx", ".xlsm", ".xls"}:
            return pd.read_excel(path, sheet_name=(sheet or 0))
    except Exception as exc:
        raise ToolError("invalid_argument", f"не удалось прочитать {path.name}: {type(exc).__name__}") from exc
    raise ToolError("unsupported", f"формат {ext or 'без расширения'} не поддержан")


def _validate_sql(sql):
    text = str(sql or "").strip()
    if not text:
        raise ToolError("invalid_argument", "SQL-запрос пуст")
    if len(text) > 8000:
        raise ToolError("invalid_argument", "SQL-запрос слишком длинный")
    if not re.match(r"^(select|with)\b", text, re.IGNORECASE):
        raise ToolError("invalid_argument", "разрешены только SELECT/WITH-запросы")
    trimmed = text.rstrip()
    if trimmed.endswith(";"):
        trimmed = trimmed[:-1].rstrip()
    if ";" in trimmed:
        raise ToolError("invalid_argument", "несколько SQL-выражений запрещены")
    return trimmed


def _query_frame(frame, sql, max_rows, max_cap=500):
    import duckdb

    safe_rows = max(1, min(int(max_rows), int(max_cap)))
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET enable_external_access=false")
        con.execute("SET threads=1")
        con.execute("SET memory_limit='256MB'")
        con.register("dataset", frame)
        cursor = con.execute(_validate_sql(sql))
        columns = [str(desc[0]) for desc in (cursor.description or [])]
        rows = cursor.fetchmany(safe_rows + 1)
        truncated = len(rows) > safe_rows
        rows = rows[:safe_rows]
        return {
            "columns": columns,
            "rows": [[jsonable(value) for value in row] for row in rows],
            "row_count": len(rows),
            "truncated": truncated,
        }
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError("invalid_argument", f"SQL не выполнен: {type(exc).__name__}") from exc
    finally:
        con.close()


def op_inspect(args, workspace):
    path = _resolve_path(args.get("path"), workspace)
    frame = _load_frame(path, str(args.get("sheet") or ""))
    sample_limit = max(0, min(int(args.get("sample_rows") or 5), 20))
    columns = [
        {
            "name": str(name),
            "dtype": str(frame[name].dtype),
            "nulls": int(frame[name].isna().sum()),
            "unique": int(frame[name].nunique(dropna=True)),
        }
        for name in frame.columns
    ]
    result = {
        "path": str(path),
        "rows": int(len(frame)),
        "column_count": int(len(frame.columns)),
        "columns": columns,
        "sample": jsonable(frame.head(sample_limit).to_dict(orient="records")),
    }
    numeric = frame.select_dtypes(include="number")
    if not numeric.empty:
        summary = numeric.describe().to_dict()
        result["numeric_summary"] = {str(name): jsonable(values) for name, values in list(summary.items())[:20]}
    return result


def op_query(args, workspace):
    path = _resolve_path(args.get("path"), workspace)
    frame = _load_frame(path, str(args.get("sheet") or ""))
    result = _query_frame(frame, args.get("sql"), args.get("max_rows") or 200)
    result["path"] = str(path)
    return result


def op_chart(args, workspace):
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    path = _resolve_path(args.get("path"), workspace)
    output = _resolve_path(args.get("output"), workspace, for_output=True)
    chart_type = str(args.get("chart_type") or "bar")
    if chart_type not in {"bar", "line", "hist", "scatter"}:
        raise ToolError("invalid_argument", "chart_type: bar|line|hist|scatter")
    ext = output.suffix.lower()
    if ext not in {".png", ".svg"}:
        raise ToolError("invalid_argument", "output должен иметь расширение .png или .svg")
    frame = _load_frame(path, str(args.get("sheet") or ""))
    max_rows = max(1, min(int(args.get("max_rows") or 5000), 20000))
    plot_frame = frame.head(max_rows)
    x = str(args.get("x") or "").strip()
    y = str(args.get("y") or "").strip()
    if x and x not in frame.columns:
        raise ToolError("invalid_argument", f"колонка x не найдена: {x}")
    if y and y not in frame.columns:
        raise ToolError("invalid_argument", f"колонка y не найдена: {y}")
    if chart_type != "hist" and (not x or not y):
        raise ToolError("invalid_argument", "для bar/line/scatter нужны колонки x и y")
    if chart_type == "hist" and not (y or x):
        raise ToolError("invalid_argument", "для hist нужна колонка x или y")
    fig, ax = plt.subplots(figsize=(8, 4.5), dpi=120)
    try:
        if chart_type == "hist":
            col = y or x
            plot_frame[col].dropna().plot(kind="hist", ax=ax, bins=20)
        elif chart_type == "scatter":
            ax.scatter(plot_frame[x], plot_frame[y])
            ax.set_xlabel(x)
            ax.set_ylabel(y)
        else:
            plot_frame.plot(kind=chart_type, x=x, y=y, ax=ax)
        title = str(args.get("title") or f"{chart_type}: {y or x}").strip()
        ax.set_title(title[:200])
        ax.grid(True, alpha=0.25)
        fig.tight_layout()
        fig.savefig(output, format=ext.lstrip("."))
    finally:
        plt.close(fig)
    return {
        "path": str(output),
        "artifact_ref": str(output),
        "chart_type": chart_type,
        "rows_plotted": int(len(plot_frame)),
        "truncated": bool(len(frame) > len(plot_frame)),
    }


def op_export(args, workspace):
    path = _resolve_path(args.get("path"), workspace)
    output = _resolve_path(args.get("output"), workspace, for_output=True)
    fmt = str(args.get("format") or "csv")
    if fmt not in {"csv", "xlsx", "json"}:
        raise ToolError("invalid_argument", "format: csv|xlsx|json")
    frame = _load_frame(path, str(args.get("sheet") or ""))
    sql = str(args.get("sql") or "").strip()
    truncated = False
    if sql:
        query_result = _query_frame(frame, sql, 10000, max_cap=10000)
        truncated = bool(query_result.get("truncated"))
        import pandas as pd
        frame = pd.DataFrame(query_result["rows"], columns=query_result["columns"])
    if not output.suffix:
        output = output.with_suffix(f".{fmt}")
    try:
        if fmt == "csv":
            frame.to_csv(output, index=False)
        elif fmt == "json":
            frame.to_json(output, orient="records", force_ascii=False, indent=2)
        else:
            frame.to_excel(output, index=False)
    except Exception as exc:
        raise ToolError("internal", f"не удалось записать {output.name}: {type(exc).__name__}") from exc
    result = {
        "path": str(output),
        "artifact_ref": str(output),
        "format": fmt,
        "rows": int(len(frame)),
    }
    if sql:
        result["truncated"] = truncated
    return result


OPS = {
    "inspect": op_inspect,
    "query": op_query,
    "chart": op_chart,
    "export": op_export,
}


def main():
    payload = json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))
    workspace = _workspace(payload.get("workspace"))
    try:
        handler = OPS.get(str(payload.get("op") or ""))
        if handler is None:
            raise ToolError("invalid_argument", "неизвестная операция")
        data = handler(payload.get("args") or {}, workspace)
    except ToolError as exc:
        emit(False, error_code=exc.code, message=exc.message)
        return
    except Exception as exc:
        emit(False, error_code="internal", message=f"{type(exc).__name__}: внутренняя ошибка runner")
        return
    emit(True, data=data)


if __name__ == "__main__":
    main()
"""


async def _invoke_runner(
    backend: _ExecBackend,
    *,
    workspace_dir: str,
    timeout_sec: int,
    op: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    data, error = await invoke_runner(
        backend,
        workspace_dir=workspace_dir,
        timeout_sec=timeout_sec,
        script=_RUNNER_SCRIPT,
        marker=_RESULT_MARKER,
        op=op,
        args=args,
    )
    if error is not None:
        message = error.get('message')
        if isinstance(message, str):
            error = {**error, 'message': mask_text(message)}
        return None, error
    return data, None


def _success_envelope(data: dict[str, Any], *, artifact_ref: str = '') -> dict[str, Any]:
    return untrusted_envelope(data, source='sandbox_data_tool', artifact_ref=artifact_ref)


def build_data_analyst_tools(  # noqa: C901 - сборка четырёх typed-инструментов
    *,
    backend: _ExecBackend,
    workspace_dir: str = '/workspace',
    timeout_sec: int = 60,
) -> tuple[Any, ...]:
    """Собрать typed-инструменты аналитика данных, привязанные к sandbox backend."""
    from langchain_core.tools import StructuredTool  # noqa: PLC0415 - тяжёлый импорт только при сборке tools

    root = posixpath.normpath(workspace_dir.strip() or '/workspace')
    effective_timeout = max(1, int(timeout_sec))

    async def inspect_dataset(
        path: str,
        sheet: str = '',
        sample_rows: int = 5,
    ) -> dict[str, Any]:
        """Показать схему, пропуски, статистику и первые строки таблицы."""
        try:
            normalized = _normalize_workspace_path(path, root)
        except ValueError as exc:
            _log.debug('data-инструмент отклонил путь', extra={'error_type': type(exc).__name__})
            return fail_envelope('invalid_argument', str(exc), impact='low')
        data, error = await _invoke_runner(
            backend,
            workspace_dir=root,
            timeout_sec=effective_timeout,
            op='inspect',
            args={'path': normalized, 'sheet': sheet, 'sample_rows': sample_rows},
        )
        return error if error is not None else _success_envelope(data or {})

    async def query_dataset(
        path: str,
        sql: str,
        sheet: str = '',
        max_rows: int = 200,
    ) -> dict[str, Any]:
        """Выполнить read-only SELECT/WITH к таблице `dataset` и вернуть строки."""
        try:
            normalized = _normalize_workspace_path(path, root)
        except ValueError as exc:
            _log.debug('data-инструмент отклонил путь', extra={'error_type': type(exc).__name__})
            return fail_envelope('invalid_argument', str(exc), impact='low')
        data, error = await _invoke_runner(
            backend,
            workspace_dir=root,
            timeout_sec=effective_timeout,
            op='query',
            args={'path': normalized, 'sql': sql, 'sheet': sheet, 'max_rows': max_rows},
        )
        return error if error is not None else _success_envelope(data or {})

    async def render_chart(
        path: str,
        output: str,
        chart_type: Literal['bar', 'line', 'hist', 'scatter'] = 'bar',
        x: str = '',
        y: str = '',
        sheet: str = '',
        title: str = '',
        max_rows: int = 5000,
    ) -> dict[str, Any]:
        """Построить PNG/SVG-график по данным и вернуть artifact_ref."""
        try:
            normalized = _normalize_workspace_path(path, root)
            output_path = _normalize_workspace_path(output, root)
        except ValueError as exc:
            _log.debug('data-инструмент отклонил путь', extra={'error_type': type(exc).__name__})
            return fail_envelope('invalid_argument', str(exc), impact='low')
        data, error = await _invoke_runner(
            backend,
            workspace_dir=root,
            timeout_sec=effective_timeout,
            op='chart',
            args={
                'path': normalized,
                'output': output_path,
                'chart_type': chart_type,
                'x': x,
                'y': y,
                'sheet': sheet,
                'title': title,
                'max_rows': max_rows,
            },
        )
        if error is not None:
            return error
        payload = data or {}
        return _success_envelope(payload, artifact_ref=str(payload.get('artifact_ref') or output_path))

    async def export_table(
        path: str,
        output: str,
        format: Literal['csv', 'xlsx', 'json'] = 'csv',  # noqa: A002 - имя аргумента задаёт контракт инструмента
        sheet: str = '',
        sql: str = '',
    ) -> dict[str, Any]:
        """Сохранить таблицу или результат SQL в CSV/XLSX/JSON внутри /workspace."""
        try:
            normalized = _normalize_workspace_path(path, root)
            output_path = _normalize_workspace_path(output, root)
        except ValueError as exc:
            _log.debug('data-инструмент отклонил путь', extra={'error_type': type(exc).__name__})
            return fail_envelope('invalid_argument', str(exc), impact='low')
        data, error = await _invoke_runner(
            backend,
            workspace_dir=root,
            timeout_sec=effective_timeout,
            op='export',
            args={
                'path': normalized,
                'output': output_path,
                'format': format,
                'sheet': sheet,
                'sql': sql,
            },
        )
        if error is not None:
            return error
        payload = data or {}
        return _success_envelope(payload, artifact_ref=str(payload.get('artifact_ref') or output_path))

    return (
        StructuredTool.from_function(
            coroutine=inspect_dataset,
            name='inspect_dataset',
            description=(
                'Изучить табличный файл в /workspace (CSV/TSV/JSON/JSONL/Parquet/XLSX): количество строк, '
                'колонки и типы, пропуски, уникальные значения, числовая сводка и пример строк. '
                'Вызывай первым перед query_dataset/render_chart.'
            ),
            args_schema=InspectDatasetArgs,
        ),
        StructuredTool.from_function(
            coroutine=query_dataset,
            name='query_dataset',
            description=(
                'Выполнить один read-only SQL-запрос SELECT/WITH к таблице `dataset` (DuckDB) '
                'для файла в /workspace и получить до 500 строк. Используй для точных агрегатов и фильтров.'
            ),
            args_schema=QueryDatasetArgs,
        ),
        StructuredTool.from_function(
            coroutine=render_chart,
            name='render_chart',
            description=(
                'Построить график bar/line/hist/scatter по данным из /workspace и сохранить PNG/SVG '
                'в /workspace; возвращает artifact_ref для показа пользователю. Данные не выдумывай.'
            ),
            args_schema=RenderChartArgs,
        ),
        StructuredTool.from_function(
            coroutine=export_table,
            name='export_table',
            description=(
                'Сохранить таблицу из /workspace (или результат SELECT/WITH) в CSV/XLSX/JSON '
                'внутри /workspace и вернуть artifact_ref.'
            ),
            args_schema=ExportTableArgs,
        ),
    )
