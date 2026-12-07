#!/usr/bin/env sh
set -eu

SOURCE="$0"
while [ -L "$SOURCE" ]; do
  DIR=$(CDPATH= cd -- "$(dirname -- "$SOURCE")" && pwd -P)
  TARGET=$(readlink -- "$SOURCE")
  case "$TARGET" in
    /*) SOURCE="$TARGET" ;;
    *) SOURCE="$DIR/$TARGET" ;;
  esac
done

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$SOURCE")" && pwd -P)
HELPER="$SCRIPT_DIR/tools/install_hooks.py"

if [ ! -f "$HELPER" ]; then
  echo "iContext: 未找到安装辅助脚本: $HELPER" >&2
  exit 1
fi

PYTHON_BIN="${ICONTEXT_PYTHON:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "iContext: 未找到 Python 解释器 ($PYTHON_BIN)，需要 Python 3.9+" >&2
  exit 1
fi

exec "$PYTHON_BIN" -B "$HELPER" "$@"
