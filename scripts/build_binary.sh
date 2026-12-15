#!/usr/bin/env bash
set -euo pipefail

# Build a standalone single-file Linux binary of uscap using PyInstaller.
# Output: dist/uscap
#
# Compatibility note:
#   The output ELF links against the build host's glibc. For wide Linux compatibility
#   (Ubuntu 20.04+ / Debian 10+ / RHEL 8+ / WSL 2), build inside an older glibc container
#   (e.g. almalinux:8 / ubuntu:20.04) or trigger .github/workflows/build-binary.yml.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -n "${PYTHON:-}" ]]; then
  PY="$PYTHON"
elif [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  PY="$REPO_ROOT/.venv/bin/python"
else
  PY="$(command -v python3)"
fi

if ! "$PY" -c "import PyInstaller" >/dev/null 2>&1; then
  echo "Error: PyInstaller is not installed in '$PY'." >&2
  echo "Install it with: $PY -m pip install -e '.[build]'" >&2
  exit 1
fi

echo "[1/3] Building standalone binary with $PY ($("$PY" --version 2>&1))..."
EXTRA_FLAGS=()
if command -v strip >/dev/null 2>&1; then
  EXTRA_FLAGS+=(--strip)
fi

"$PY" -m PyInstaller \
  --onefile \
  --clean \
  --noconfirm \
  --name uscap \
  --paths "$REPO_ROOT/src" \
  --specpath "$REPO_ROOT/build" \
  --collect-submodules textual \
  --collect-data textual \
  --collect-submodules rich._unicode_data \
  --collect-submodules mcp \
  --collect-data mcp \
  --hidden-import uscap.tui \
  --hidden-import uscap.mcp_server \
  --hidden-import uscap.setup_env \
  "${EXTRA_FLAGS[@]}" \
  "$REPO_ROOT/src/uscap/__main__.py"

BIN="$REPO_ROOT/dist/uscap"
if [[ ! -x "$BIN" ]]; then
  echo "Error: expected binary not found at $BIN" >&2
  exit 1
fi

echo "[2/3] Running smoke tests on $BIN..."
"$BIN" --help >/dev/null
OUT_CDB="$("$BIN" decode "12 00 00 00 24 00" --json)"
grep -q "INQUIRY" <<<"$OUT_CDB"
OUT_ERR="$("$BIN" decode --type errno -32 --json)"
grep -q "USBD_STATUS_STALL_PID" <<<"$OUT_ERR"
"$BIN" list --json >/dev/null
"$BIN" tui --help >/dev/null
"$BIN" mcp --help >/dev/null
"$BIN" setup --status >/dev/null || true

echo "[3/3] Build summary:"
ls -lh "$BIN"
if command -v objdump >/dev/null 2>&1; then
  MAX_GLIBC="$(objdump -T "$BIN" 2>/dev/null | grep -oE 'GLIBC_[0-9]+\.[0-9]+' | sort -Vu | tail -n 1 || true)"
  if [[ -n "$MAX_GLIBC" ]]; then
    echo "Minimum required glibc (bootloader): ${MAX_GLIBC#GLIBC_} (from $MAX_GLIBC)"
  fi
fi
echo "[OK] Standalone binary ready: $BIN"
