"""Снимок стенда: параметры, ограничения адреса и контракт результата."""

from __future__ import annotations

from pathlib import Path

import pytest

from sisyphus_devtools import screenshot


def _request(**overrides: object) -> screenshot.CaptureRequest:
    params: dict[str, object] = {'url': 'http://127.0.0.1:8913/', 'out': Path('shot.png')}
    params.update(overrides)
    return screenshot.CaptureRequest(**params)  # type: ignore[arg-type]


def test_viewport_is_parsed() -> None:
    """`ШxВ` превращается в размеры; русская `х` тоже принимается."""
    assert screenshot.parse_viewport('1280x720') == (1280, 720)
    assert screenshot.parse_viewport('390х844') == (390, 844)


@pytest.mark.parametrize('raw', ['1280', '1280x0', 'axb', '1280x720x900'])
def test_invalid_viewport_is_rejected(raw: str) -> None:
    """Кривой viewport не доходит до браузера."""
    with pytest.raises(ValueError, match='Viewport'):
        screenshot.parse_viewport(raw)


def test_default_output_lives_in_artifacts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Без `--out` снимок идёт в gitignored каталог артефактов."""
    monkeypatch.setattr(screenshot, 'repo_root', lambda: tmp_path)
    out = screenshot.resolve_output(None)
    assert out.parent == tmp_path / 'logs' / 'devtools' / 'screenshots'
    assert out.suffix == '.png'


def test_explicit_output_is_kept(tmp_path: Path) -> None:
    """Явный путь не переписывается."""
    target = tmp_path / 'a.png'
    assert screenshot.resolve_output(target) == target


def test_remote_host_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Удалённая страница запрещена без явного разрешения."""
    monkeypatch.delenv('SISYPHUS_DEVTOOLS_ALLOW_REMOTE_UI', raising=False)
    assert screenshot._check_url('http://127.0.0.1:8913/') == 'http://127.0.0.1:8913/'
    with pytest.raises(ValueError, match='Удалённая'):
        screenshot._check_url('https://example.com/')


def test_remote_host_allowed_by_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаг разрешает удалённый стенд."""
    monkeypatch.setenv('SISYPHUS_DEVTOOLS_ALLOW_REMOTE_UI', '1')
    assert screenshot._check_url('https://example.com/') == 'https://example.com/'


def test_capture_reports_artifact(tmp_path: Path) -> None:
    """Успешный снимок возвращает путь и размер файла."""
    target = tmp_path / 'shot.png'

    def renderer(request: screenshot.CaptureRequest) -> None:
        request.out.write_bytes(b'\x89PNG\r\n')

    result = screenshot.capture(_request(out=target), renderer=renderer)

    assert result.status == 'ok'
    assert result.artifacts == [str(target)]
    assert result.details['bytes'] == 6


def test_capture_without_file_fails(tmp_path: Path) -> None:
    """Рендерер, который ничего не записал, не считается успехом."""
    result = screenshot.capture(_request(out=tmp_path / 'absent.png'), renderer=lambda _request: None)

    assert (result.status, result.reason) == ('failed', 'file_not_written')


def test_capture_maps_missing_renderer_to_blocked() -> None:
    """Нет Playwright — `blocked`, а не `failed`: проверка не выполнялась."""

    def renderer(_request: screenshot.CaptureRequest) -> None:
        raise screenshot.RendererMissingError('нет пакета')

    result = screenshot.capture(_request(), renderer=renderer)

    assert (result.status, result.reason) == ('blocked', 'playwright_missing')


def test_capture_reports_invalid_url() -> None:
    """Небезопасный адрес не запускает браузер."""
    result = screenshot.capture(_request(url='file:///etc/passwd'))

    assert (result.status, result.reason) == ('failed', 'invalid_request')
