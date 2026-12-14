#!/usr/bin/env bash
set -euo pipefail

# uscap kernel tracing & permission setup script (idempotent, isolated tracefs instance).
# Standalone bash fallback for `uscap setup` (for boot persistence, use `sudo uscap setup --persist`).
# Never modifies global trace_clock or global events/scsi/*, and installs no systemd service.

GROUP_NAME="uscap"
INSTANCE_NAME="uscap"
UDEV_RULE_FILE="/etc/udev/rules.d/99-uscap.rules"
SCSI_EVENTS=(
  scsi_dispatch_cmd_start
  scsi_dispatch_cmd_done
  scsi_dispatch_cmd_error
  scsi_dispatch_cmd_timeout
  scsi_eh_wakeup
)

MODE="setup"
TARGET_USER="${SUDO_USER:-}"
INSTALL_UDEV=1

usage() {
  cat <<'EOF'
Usage:
  sudo ./scripts/setup_env.sh [--user <username>] [--no-udev]
  ./scripts/setup_env.sh --status
  sudo ./scripts/setup_env.sh --teardown

Options:
  --user <name>   Add specified user to the 'uscap' group (defaults to $SUDO_USER)
  --no-udev       Skip writing /etc/udev/rules.d/99-uscap.rules
  --status        Read-only diagnostic check (does not require root)
  --teardown      Disable and remove the isolated tracefs instance
  -h, --help      Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)
      [[ $# -ge 2 ]] || { echo "Error: --user requires a username" >&2; exit 2; }
      TARGET_USER="$2"
      shift 2
      ;;
    --no-udev)
      INSTALL_UDEV=0
      shift
      ;;
    --status)
      MODE="status"
      shift
      ;;
    --teardown)
      MODE="teardown"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

detect_tracefs_root() {
  if [[ -d /sys/kernel/tracing ]]; then
    echo "/sys/kernel/tracing"
  elif [[ -d /sys/kernel/debug/tracing ]]; then
    echo "/sys/kernel/debug/tracing"
  else
    echo ""
  fi
}

require_root() {
  if [[ "${EUID}" -ne 0 ]]; then
    echo "Error: this operation requires root privileges. Run with sudo." >&2
    exit 1
  fi
}

show_status() {
  local tracefs_root instance_dir
  tracefs_root="$(detect_tracefs_root)"
  instance_dir="${tracefs_root:+${tracefs_root}/instances/${INSTANCE_NAME}}"

  echo "=== uscap Environment Status ==="
  if lsmod 2>/dev/null | grep -q '^usbmon\b' || compgen -G "/dev/usbmon*" >/dev/null 2>&1; then
    echo "[OK]   usbmon available (kernel module or built-in)"
  else
    echo "[MISS] usbmon NOT loaded (run: sudo ./scripts/setup_env.sh)"
  fi

  if compgen -G "/dev/usbmon*" >/dev/null 2>&1; then
    echo "[OK]   /dev/usbmon* present: $(ls -ld /dev/usbmon0 2>/dev/null || ls -ld /dev/usbmon* | head -n 1)"
  else
    echo "[MISS] /dev/usbmon* device nodes not found"
  fi

  if getent group "$GROUP_NAME" >/dev/null 2>&1; then
    echo "[OK]   group '$GROUP_NAME' exists: $(getent group "$GROUP_NAME")"
  else
    echo "[MISS] group '$GROUP_NAME' does not exist"
  fi

  if id -nG "${USER:-$(whoami)}" 2>/dev/null | tr ' ' '\n' | grep -qx "$GROUP_NAME"; then
    echo "[OK]   current user '${USER:-$(whoami)}' is in group '$GROUP_NAME'"
  else
    echo "[WARN] current user '${USER:-$(whoami)}' is NOT in active group '$GROUP_NAME' (re-login after setup)"
  fi

  if [[ -n "$tracefs_root" ]]; then
    echo "[OK]   tracefs root: $tracefs_root"
    if [[ -d "$instance_dir" ]]; then
      echo "[OK]   isolated instance exists: $instance_dir"
      if [[ -r "$instance_dir/trace_pipe" ]]; then
        echo "[OK]   trace_pipe is readable by current user"
      else
        echo "[WARN] trace_pipe is not readable by current user"
      fi
    else
      echo "[MISS] isolated instance not found: $instance_dir"
    fi
  else
    echo "[MISS] tracefs not mounted at /sys/kernel/tracing or /sys/kernel/debug/tracing"
  fi

  if [[ -f "$UDEV_RULE_FILE" ]]; then
    echo "[OK]   udev rule installed: $UDEV_RULE_FILE"
  else
    echo "[INFO] udev rule not installed ($UDEV_RULE_FILE)"
  fi
}

do_teardown() {
  require_root
  local tracefs_root instance_dir
  tracefs_root="$(detect_tracefs_root)"
  instance_dir="${tracefs_root:+${tracefs_root}/instances/${INSTANCE_NAME}}"

  if [[ -n "$instance_dir" && -d "$instance_dir" ]]; then
    echo 0 > "$instance_dir/tracing_on" 2>/dev/null || true
    for ev in "${SCSI_EVENTS[@]}"; do
      if [[ -w "$instance_dir/events/scsi/$ev/enable" ]]; then
        echo 0 > "$instance_dir/events/scsi/$ev/enable" || true
      fi
    done
    rmdir "$instance_dir"
    echo "[OK] Removed isolated tracefs instance: $instance_dir"
  else
    echo "[INFO] Isolated tracefs instance not present; nothing to remove."
  fi
}

do_setup() {
  require_root

  # 1. Group & user membership
  if ! getent group "$GROUP_NAME" >/dev/null 2>&1; then
    groupadd --system "$GROUP_NAME"
    echo "[OK] Created system group '$GROUP_NAME'"
  fi
  if [[ -n "$TARGET_USER" ]]; then
    usermod -aG "$GROUP_NAME" "$TARGET_USER"
    echo "[OK] Added user '$TARGET_USER' to group '$GROUP_NAME'"
  fi

  # 2. Load usbmon & configure /dev/usbmon* permissions
  modprobe usbmon
  if compgen -G "/dev/usbmon*" >/dev/null 2>&1; then
    chgrp "$GROUP_NAME" /dev/usbmon*
    chmod 0640 /dev/usbmon*
    echo "[OK] Configured /dev/usbmon* permissions (root:${GROUP_NAME} 0640)"
  fi

  # 3. Optional udev rule for persistent /dev/usbmon* group ownership
  if [[ "$INSTALL_UDEV" -eq 1 ]]; then
    cat > "$UDEV_RULE_FILE" <<EOF
# Managed by uscap scripts/setup_env.sh
SUBSYSTEM=="usbmon", KERNEL=="usbmon*", GROUP="${GROUP_NAME}", MODE="0640"
EOF
    chmod 0644 "$UDEV_RULE_FILE"
    if command -v udevadm >/dev/null 2>&1; then
      udevadm control --reload-rules || true
      udevadm trigger --subsystem-match=usbmon || true
    fi
    echo "[OK] Installed udev rule: $UDEV_RULE_FILE"
  fi

  # 4. Isolated tracefs instance (never modifies global trace_clock or global events)
  local tracefs_root instance_dir
  tracefs_root="$(detect_tracefs_root)"
  if [[ -z "$tracefs_root" ]]; then
    echo "Error: tracefs is not mounted at /sys/kernel/tracing or /sys/kernel/debug/tracing." >&2
    exit 1
  fi

  instance_dir="${tracefs_root}/instances/${INSTANCE_NAME}"
  mkdir -p "$instance_dir"

  # Allow 'uscap' group to traverse into the isolated instance only
  chgrp "$GROUP_NAME" "$tracefs_root" "${tracefs_root}/instances" "$instance_dir"
  chmod g+rx "$tracefs_root" "${tracefs_root}/instances" "$instance_dir"

  # Keep tracing idle until CaptureSession.start() enables it
  echo 0 > "$instance_dir/tracing_on"
  echo mono > "$instance_dir/trace_clock"
  # Wake trace_pipe immediately on every SCSI event (Linux 6.2+/7.0 defaults to 50%)
  if [[ -w "$instance_dir/buffer_percent" ]]; then
    echo 0 > "$instance_dir/buffer_percent"
  fi

  for ev in "${SCSI_EVENTS[@]}"; do
    local enable_file="${instance_dir}/events/scsi/${ev}/enable"
    if [[ -e "$enable_file" ]]; then
      echo 1 > "$enable_file"
    else
      echo "[WARN] SCSI tracepoint not found on this kernel: $ev" >&2
    fi
  done

  # Grant uscap group read on trace_pipe and read/write on trace + tracing_on
  chgrp "$GROUP_NAME" "$instance_dir/trace_pipe" "$instance_dir/trace" "$instance_dir/tracing_on" "$instance_dir/trace_clock"
  chmod 0640 "$instance_dir/trace_pipe"
  chmod 0660 "$instance_dir/trace" "$instance_dir/tracing_on"
  chmod 0440 "$instance_dir/trace_clock"

  echo "[OK] Isolated tracefs instance ready: $instance_dir (clock=mono, tracing_on=0)"
  if [[ -n "$TARGET_USER" ]]; then
    echo "[NOTE] Re-login or run 'newgrp ${GROUP_NAME}' so group membership takes effect."
  fi
}

case "$MODE" in
  status) show_status ;;
  teardown) do_teardown ;;
  setup) do_setup ;;
esac
