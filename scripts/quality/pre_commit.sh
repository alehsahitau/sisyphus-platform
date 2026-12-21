#!/usr/bin/env sh
# Быстрый quality gate: линт, формат, типы, семантика комментариев, политика
# логирования, архитектурные контракты.
# Полный гейт с тестами и покрытием — `make check`; здесь только дешёвые проверки.

set -u

# Корень проверяется по маркеру файла: неверная глубина `..` иначе даёт работу
# в пустом каталоге вместо репозитория.
REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
if [ ! -f "$REPO_ROOT/pyproject.toml" ]; then
    echo "[ERROR] не найден корень репозитория от $0: $REPO_ROOT" >&2
    exit 1
fi
cd "$REPO_ROOT" || exit 1

UV_BIN="${UV:-}"
if [ -z "$UV_BIN" ]; then
    if command -v uv >/dev/null 2>&1; then
        UV_BIN=uv
    elif command -v uv.exe >/dev/null 2>&1; then
        UV_BIN=uv.exe
    else
        echo "[ERROR] uv не найден в PATH" >&2
        exit 1
    fi
fi

status=0
run() {
    echo "==> $*"
    "$@" || status=1
}

mode=full
quiet=no
for arg in "$@"; do
    case "$arg" in
        --staged) mode=staged ;;
        --quiet) quiet=yes ;;
    esac
done

if [ "$mode" = "staged" ]; then
    # Хук проверяет только добавленные Python-файлы: чужая незавершённая работа
    # в дереве не должна блокировать коммит. Полный прогон — `make check-fast`.
    staged_list="${TMPDIR:-/tmp}/sisyphus-staged.$$"
    trap 'rm -f "$staged_list"' EXIT HUP INT TERM
    # Отдельный проект со своим гейтом не проверяется корневыми конфигами
    # инструментов: devtools/agent — make agent-toolkit-check.
    git diff --cached --name-only --diff-filter=ACM -- '*.py' | grep -v '^devtools/agent/' > "$staged_list" || true
    if [ ! -s "$staged_list" ]; then
        echo "Python-файлов в индексе нет: проверки пропущены"
        exit 0
    fi
    # Путь с пробелом не должен молча выпасть из проверки: читаем список построчно
    # и складываем позиционные аргументы без разбиения по IFS.
    set --
    partial=""
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        set -- "$@" "$file"
        # Инструменты читают рабочие файлы, поэтому частичный staging проверил бы не
        # то содержимое, которое попадёт в коммит. Такой коммит блокируем явно.
        if ! git diff --quiet -- "$file"; then
            partial="$partial $file"
        fi
    done < "$staged_list"
    if [ -n "$partial" ]; then
        echo "[ERROR] Файлы изменены после staging:$partial" >&2
        echo "Добавьте их в индекс целиком (git add) или отложите вторую правку." >&2
        exit 1
    fi
    run "$UV_BIN" run ruff check "$@"
    run "$UV_BIN" run ruff format --check "$@"
    run "$UV_BIN" run ty check "$@"
    if [ "$quiet" = "yes" ]; then
        noise=$("$UV_BIN" run python scripts/quality/semantic_noise.py "$@" 2>&1) || {
            echo "$noise"
            status=1
        }
        lint=$("$UV_BIN" run python scripts/quality/observability_lint.py "$@" 2>&1) || {
            echo "$lint"
            status=1
        }
    else
        run "$UV_BIN" run python scripts/quality/semantic_noise.py "$@"
        run "$UV_BIN" run python scripts/quality/observability_lint.py "$@"
    fi
else
    run "$UV_BIN" run ruff check .
    run "$UV_BIN" run ruff format --check .
    run "$UV_BIN" run ty check src tests scripts devtools/audit devtools/sync
    if [ "$quiet" = "yes" ]; then
        noise=$("$UV_BIN" run python scripts/quality/semantic_noise.py 2>&1) || {
            echo "$noise"
            status=1
        }
        lint=$("$UV_BIN" run python scripts/quality/observability_lint.py 2>&1) || {
            echo "$lint"
            status=1
        }
    else
        run "$UV_BIN" run python scripts/quality/semantic_noise.py
        run "$UV_BIN" run python scripts/quality/domain_trace.py --check
        run "$UV_BIN" run python scripts/quality/observability_lint.py
    fi
fi
run "$UV_BIN" run pytest tests/contract -q

if [ "$status" -ne 0 ]; then
    echo ""
    echo "Quality gate не пройден. Автоформат: make fmt; обход хука: git commit --no-verify." >&2
fi
exit "$status"
