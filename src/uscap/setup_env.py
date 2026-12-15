"""Kernel tracing and permission setup for uscap (isolated tracefs + usbmon)."""

from __future__ import annotations

import grp
import os
import pwd
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

GROUP_NAME = "uscap"
INSTANCE_NAME = "uscap"
UDEV_RULE_FILE = Path("/etc/udev/rules.d/99-uscap.rules")
MODULES_LOAD_FILE = Path("/etc/modules-load.d/uscap.conf")
SYSTEMD_UNIT_NAME = "uscap-tracefs.service"
SYSTEMD_UNIT_FILE = Path(f"/etc/systemd/system/{SYSTEMD_UNIT_NAME}")

SCSI_EVENTS: tuple[str, ...] = (
    "scsi_dispatch_cmd_start",
    "scsi_dispatch_cmd_done",
    "scsi_dispatch_cmd_error",
    "scsi_dispatch_cmd_timeout",
    "scsi_eh_wakeup",
)

StatusLevel = Literal["OK", "WARN", "MISS", "INFO"]


class SetupError(RuntimeError):
    """Raised when kernel tracing setup or teardown fails."""


@dataclass(frozen=True, slots=True)
class SetupPaths:
    """Injectable filesystem paths so setup logic is 100% unit-testable offline."""

    tracefs_candidates: tuple[Path, ...] = (
        Path("/sys/kernel/tracing"),
        Path("/sys/kernel/debug/tracing"),
    )
    dev_dir: Path = Path("/dev")
    udev_rule_file: Path = UDEV_RULE_FILE
    modules_load_file: Path = MODULES_LOAD_FILE
    systemd_unit_file: Path = SYSTEMD_UNIT_FILE


@dataclass(frozen=True, slots=True)
class StatusCheck:
    """Single read-only environment diagnostic result."""

    level: StatusLevel
    message: str


CommandRunner = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def _default_run_cmd(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, text=True, capture_output=True)


def detect_tracefs_root(paths: SetupPaths = SetupPaths()) -> Path | None:
    """Return the first mounted tracefs root directory, or None if unavailable."""
    for candidate in paths.tracefs_candidates:
        if candidate.is_dir():
            return candidate
    return None


def _list_usbmon_nodes(dev_dir: Path) -> list[Path]:
    if not dev_dir.is_dir():
        return []
    return sorted(dev_dir.glob("usbmon*"))


def _resolve_group_gid(group_name: str = GROUP_NAME) -> int | None:
    try:
        return grp.getgrnam(group_name).gr_gid
    except KeyError:
        return None


def _safe_chgrp_chmod(
    path: Path,
    gid: int,
    mode: int | None = None,
    *,
    add_rx: bool = False,
) -> None:
    if not path.exists():
        return
    os.chown(path, -1, gid)
    if mode is not None:
        os.chmod(path, mode)
    elif add_rx:
        cur_mode = stat.S_IMODE(path.stat().st_mode)
        os.chmod(path, cur_mode | stat.S_IRGRP | stat.S_IXGRP)


def _write_text_file(path: Path, content: str, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mode is not None:
        os.chmod(path, mode)


def _resolve_exec_start(uscap_exe: str | None = None) -> str:
    if uscap_exe:
        return uscap_exe
    # PyInstaller / frozen single-file executable: sys.executable IS the uscap binary itself
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve())
    argv0 = Path(sys.argv[0]) if sys.argv else None
    if argv0 and argv0.name == "uscap" and argv0.exists():
        return str(argv0.resolve())
    found = shutil.which("uscap")
    if found:
        return str(Path(found).resolve())
    return f"{Path(sys.executable).resolve()} -m uscap"


def render_systemd_unit(exec_start: str) -> str:
    """Generate the opt-in oneshot systemd service restoring isolated tracefs on boot."""
    return (
        "# Managed by uscap setup --persist\n"
        "[Unit]\n"
        "Description=Initialize uscap isolated tracefs instance and permissions\n"
        "After=local-fs.target systemd-modules-load.service systemd-udev-settle.service\n"
        "ConditionPathIsDirectory=/sys/kernel/tracing\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_start} setup --no-udev\n"
        "RemainAfterExit=yes\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def bootstrap_kernel_tracing(
    *,
    paths: SetupPaths = SetupPaths(),
    run_cmd: CommandRunner = _default_run_cmd,
    group_gid: int | None = None,
    warn_cb: Callable[[str], None] | None = None,
) -> Path:
    """Ensure usbmon and the isolated /sys/kernel/tracing/instances/uscap instance are ready.

    Never touches global trace_clock or global events/scsi/*.
    """
    # 1. Load usbmon if /dev/usbmon* nodes are not already present
    usbmon_nodes = _list_usbmon_nodes(paths.dev_dir)
    if not usbmon_nodes:
        res = run_cmd(["modprobe", "usbmon"])
        usbmon_nodes = _list_usbmon_nodes(paths.dev_dir)
        if res.returncode != 0 and not usbmon_nodes:
            detail = (res.stderr or res.stdout or "").strip()
            raise SetupError(
                f"Failed to load 'usbmon' kernel module{f': {detail}' if detail else ''}. "
                "Verify CONFIG_USB_MON is enabled in your kernel."
            )

    if group_gid is not None:
        for node in usbmon_nodes:
            _safe_chgrp_chmod(node, group_gid, 0o640)

    # 2. Create and configure isolated tracefs instance
    tracefs_root = detect_tracefs_root(paths)
    if tracefs_root is None:
        raise SetupError(
            "tracefs is not mounted at /sys/kernel/tracing or /sys/kernel/debug/tracing."
        )

    instances_dir = tracefs_root / "instances"
    instance_dir = instances_dir / INSTANCE_NAME
    instance_dir.mkdir(parents=True, exist_ok=True)

    # Keep tracing idle until CaptureSession.start() enables it
    (instance_dir / "tracing_on").write_text("0\n", encoding="utf-8")
    (instance_dir / "trace_clock").write_text("mono\n", encoding="utf-8")

    buffer_percent = instance_dir / "buffer_percent"
    if buffer_percent.exists():
        try:
            buffer_percent.write_text("0\n", encoding="utf-8")
        except OSError:
            pass

    for ev in SCSI_EVENTS:
        enable_file = instance_dir / "events" / "scsi" / ev / "enable"
        if enable_file.exists():
            enable_file.write_text("1\n", encoding="utf-8")
        elif warn_cb is not None:
            warn_cb(f"SCSI tracepoint not found on this kernel: {ev}")

    if group_gid is not None:
        _safe_chgrp_chmod(tracefs_root, group_gid, add_rx=True)
        _safe_chgrp_chmod(instances_dir, group_gid, add_rx=True)
        _safe_chgrp_chmod(instance_dir, group_gid, add_rx=True)
        _safe_chgrp_chmod(instance_dir / "trace_pipe", group_gid, 0o640)
        _safe_chgrp_chmod(instance_dir / "trace", group_gid, 0o660)
        _safe_chgrp_chmod(instance_dir / "tracing_on", group_gid, 0o660)
        _safe_chgrp_chmod(instance_dir / "trace_clock", group_gid, 0o440)

    return instance_dir


def _clock_is_mono(clock_txt: str) -> bool:
    return "[mono]" in clock_txt or clock_txt.strip() == "mono"


def _is_instance_ready(instance_dir: Path) -> bool:
    if not instance_dir.is_dir():
        return False
    if not (instance_dir / "trace_pipe").exists():
        return False
    clock_file = instance_dir / "trace_clock"
    if clock_file.exists():
        try:
            if not _clock_is_mono(clock_file.read_text(encoding="utf-8")):
                return False
        except OSError:
            return False
    first_event = instance_dir / "events" / "scsi" / SCSI_EVENTS[0] / "enable"
    if first_event.exists():
        try:
            if first_event.read_text(encoding="utf-8").strip() != "1":
                return False
        except OSError:
            return False
    return True


def ensure_root_runtime_ready(
    trace_dir: Path | None = None,
    *,
    paths: SetupPaths = SetupPaths(),
    run_cmd: CommandRunner = _default_run_cmd,
    geteuid: Callable[[], int] = os.geteuid,
    group_gid_resolver: Callable[[str], int | None] = _resolve_group_gid,
) -> bool:
    """Auto-bootstrap usbmon and isolated tracefs when running directly as root.

    Allows zero-setup one-off runs (e.g. `sudo uscap tui`) on fresh Linux test
    machines without modifying groups, udev rules, or systemd services.
    Returns True if bootstrapping ran, False if non-root or already ready.
    """
    if geteuid() != 0:
        return False

    if trace_dir is not None and (trace_dir / "trace_pipe").exists():
        return False

    usbmon_ready = bool(_list_usbmon_nodes(paths.dev_dir))
    tracefs_root = detect_tracefs_root(paths)
    instance_dir = (
        trace_dir
        if trace_dir is not None
        else (tracefs_root / "instances" / INSTANCE_NAME if tracefs_root is not None else None)
    )
    trace_ready = instance_dir is not None and _is_instance_ready(instance_dir)

    if usbmon_ready and trace_ready:
        return False

    # Preserve existing uscap group ownership if the group already exists on host
    gid = group_gid_resolver(GROUP_NAME)
    bootstrap_kernel_tracing(paths=paths, run_cmd=run_cmd, group_gid=gid)
    return True


def setup_environment(
    *,
    user: str | None = None,
    install_udev: bool = True,
    persist: bool = False,
    uscap_exe: str | None = None,
    paths: SetupPaths = SetupPaths(),
    run_cmd: CommandRunner = _default_run_cmd,
    geteuid: Callable[[], int] = os.geteuid,
    group_gid_resolver: Callable[[str], int | None] = _resolve_group_gid,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Configure uscap group, usbmon permissions, isolated tracefs, and optional persistence."""
    if geteuid() != 0:
        raise SetupError("This operation requires root privileges. Run with sudo.")

    messages: list[str] = []
    target_user = user if user is not None else os.environ.get("SUDO_USER", "")

    # 1. Group & user membership
    gid = group_gid_resolver(GROUP_NAME)
    if gid is None:
        res = run_cmd(["groupadd", "--system", GROUP_NAME])
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise SetupError(f"Failed to create group '{GROUP_NAME}': {detail}")
        messages.append(f"[OK] Created system group '{GROUP_NAME}'")
        gid = group_gid_resolver(GROUP_NAME)

    if target_user:
        res = run_cmd(["usermod", "-aG", GROUP_NAME, target_user])
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise SetupError(
                f"Failed to add user '{target_user}' to group '{GROUP_NAME}': {detail}"
            )
        messages.append(f"[OK] Added user '{target_user}' to group '{GROUP_NAME}'")

    # 2. Load usbmon & configure isolated tracefs instance
    warnings: list[str] = []
    instance_dir = bootstrap_kernel_tracing(
        paths=paths,
        run_cmd=run_cmd,
        group_gid=gid,
        warn_cb=warnings.append,
    )
    for w in warnings:
        messages.append(f"[WARN] {w}")

    if _list_usbmon_nodes(paths.dev_dir):
        messages.append(
            f"[OK] Configured {paths.dev_dir}/usbmon* permissions (root:{GROUP_NAME} 0640)"
        )
    messages.append(
        f"[OK] Isolated tracefs instance ready: {instance_dir} "
        "(clock=mono, buffer_percent=0, tracing_on=0)"
    )

    # 3. Optional udev rule for persistent /dev/usbmon* group ownership
    if install_udev:
        udev_content = (
            "# Managed by uscap setup\n"
            f'SUBSYSTEM=="usbmon", KERNEL=="usbmon*", GROUP="{GROUP_NAME}", MODE="0640"\n'
        )
        _write_text_file(paths.udev_rule_file, udev_content, mode=0o644)
        if which("udevadm"):
            run_cmd(["udevadm", "control", "--reload-rules"])
            run_cmd(["udevadm", "trigger", "--subsystem-match=usbmon"])
        messages.append(f"[OK] Installed udev rule: {paths.udev_rule_file}")

    # 4. Opt-in boot persistence (modules-load.d + systemd oneshot unit)
    if persist:
        _write_text_file(
            paths.modules_load_file,
            "# Managed by uscap setup --persist\nusbmon\n",
            mode=0o644,
        )
        messages.append(f"[OK] Installed boot module config: {paths.modules_load_file}")

        exec_start = _resolve_exec_start(uscap_exe)
        _write_text_file(paths.systemd_unit_file, render_systemd_unit(exec_start), mode=0o644)
        if which("systemctl"):
            run_cmd(["systemctl", "daemon-reload"])
            res = run_cmd(["systemctl", "enable", SYSTEMD_UNIT_NAME])
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                messages.append(
                    f"[WARN] Installed {paths.systemd_unit_file}, "
                    f"but systemctl enable failed: {detail}"
                )
            else:
                messages.append(f"[OK] Enabled boot persistence unit: {paths.systemd_unit_file}")
        else:
            messages.append(
                f"[WARN] Wrote {paths.systemd_unit_file}, "
                "but 'systemctl' was not found on this host."
            )

    if target_user:
        messages.append(
            f"[NOTE] Re-login or run 'newgrp {GROUP_NAME}' so group membership "
            "takes effect immediately."
        )

    return messages


def teardown_environment(
    *,
    paths: SetupPaths = SetupPaths(),
    run_cmd: CommandRunner = _default_run_cmd,
    geteuid: Callable[[], int] = os.geteuid,
    which: Callable[[str], str | None] = shutil.which,
) -> list[str]:
    """Disable and remove the isolated tracefs instance and any installed boot persistence files."""
    if geteuid() != 0:
        raise SetupError("This operation requires root privileges. Run with sudo.")

    messages: list[str] = []
    tracefs_root = detect_tracefs_root(paths)
    instance_dir = tracefs_root / "instances" / INSTANCE_NAME if tracefs_root is not None else None

    if instance_dir is not None and instance_dir.is_dir():
        tracing_on = instance_dir / "tracing_on"
        if tracing_on.exists():
            try:
                tracing_on.write_text("0\n", encoding="utf-8")
            except OSError:
                pass
        for ev in SCSI_EVENTS:
            enable_file = instance_dir / "events" / "scsi" / ev / "enable"
            if enable_file.exists():
                try:
                    enable_file.write_text("0\n", encoding="utf-8")
                except OSError:
                    pass
        try:
            instance_dir.rmdir()
        except OSError as exc:
            raise SetupError(f"Failed to remove tracefs instance '{instance_dir}': {exc}") from exc
        messages.append(f"[OK] Removed isolated tracefs instance: {instance_dir}")
    else:
        messages.append("[INFO] Isolated tracefs instance not present; nothing to remove.")

    if paths.systemd_unit_file.exists():
        if which("systemctl"):
            run_cmd(["systemctl", "disable", SYSTEMD_UNIT_NAME])
        paths.systemd_unit_file.unlink()
        if which("systemctl"):
            run_cmd(["systemctl", "daemon-reload"])
        messages.append(f"[OK] Removed boot persistence unit: {paths.systemd_unit_file}")

    if paths.modules_load_file.exists():
        paths.modules_load_file.unlink()
        messages.append(f"[OK] Removed boot module config: {paths.modules_load_file}")

    return messages


def collect_status(
    *,
    current_user: str | None = None,
    paths: SetupPaths = SetupPaths(),
    run_cmd: CommandRunner = _default_run_cmd,
    group_gid_resolver: Callable[[str], int | None] = _resolve_group_gid,
    active_groups_fn: Callable[[], list[int]] = os.getgroups,
) -> list[StatusCheck]:
    """Run read-only diagnostic checks for usbmon, group, isolated tracefs, and persistence."""
    checks: list[StatusCheck] = []
    usbmon_nodes = _list_usbmon_nodes(paths.dev_dir)

    lsmod_has_usbmon = False
    try:
        lsmod = run_cmd(["lsmod"])
        if lsmod.returncode == 0:
            lsmod_has_usbmon = any(
                line.startswith("usbmon ") or line.startswith("usbmon\t")
                for line in lsmod.stdout.splitlines()
            )
    except OSError:
        lsmod_has_usbmon = False

    if usbmon_nodes or lsmod_has_usbmon:
        checks.append(StatusCheck("OK", "usbmon available (kernel module or built-in)"))
    else:
        checks.append(
            StatusCheck("MISS", "usbmon NOT loaded (run: sudo \"$(command -v uscap)\" setup)")
        )

    if usbmon_nodes:
        sample = usbmon_nodes[0]
        readable = os.access(sample, os.R_OK)
        level: StatusLevel = "OK" if readable else "WARN"
        suffix = "readable" if readable else "not readable by current user"
        checks.append(
            StatusCheck(
                level,
                f"{paths.dev_dir}/usbmon* present "
                f"({len(usbmon_nodes)} nodes, {sample.name} {suffix})",
            )
        )
    else:
        checks.append(StatusCheck("MISS", f"{paths.dev_dir}/usbmon* device nodes not found"))

    gid = group_gid_resolver(GROUP_NAME)
    if gid is not None:
        checks.append(StatusCheck("OK", f"group '{GROUP_NAME}' exists (gid={gid})"))
    else:
        checks.append(StatusCheck("MISS", f"group '{GROUP_NAME}' does not exist"))

    if current_user is None:
        try:
            current_user = pwd.getpwuid(os.getuid()).pw_name
        except KeyError:
            current_user = os.environ.get("USER", str(os.getuid()))

    if gid is not None and (gid in active_groups_fn() or os.geteuid() == 0):
        checks.append(
            StatusCheck("OK", f"current session '{current_user}' has '{GROUP_NAME}' access")
        )
    elif gid is not None:
        checks.append(
            StatusCheck(
                "WARN",
                f"current user '{current_user}' is NOT in active group '{GROUP_NAME}' "
                "(run 'newgrp uscap' or re-login)",
            )
        )

    tracefs_root = detect_tracefs_root(paths)
    if tracefs_root is not None:
        checks.append(StatusCheck("OK", f"tracefs root: {tracefs_root}"))
        instance_dir = tracefs_root / "instances" / INSTANCE_NAME
        if instance_dir.is_dir():
            checks.append(StatusCheck("OK", f"isolated instance exists: {instance_dir}"))
            clock_file = instance_dir / "trace_clock"
            if clock_file.exists():
                try:
                    clock_txt = clock_file.read_text(encoding="utf-8")
                    if _clock_is_mono(clock_txt):
                        checks.append(StatusCheck("OK", "trace_clock is set to [mono]"))
                    else:
                        checks.append(StatusCheck("WARN", "trace_clock is NOT set to [mono]"))
                except OSError:
                    checks.append(
                        StatusCheck("WARN", "trace_clock is not readable by current user")
                    )
            pipe_path = instance_dir / "trace_pipe"
            if os.access(pipe_path, os.R_OK):
                checks.append(StatusCheck("OK", "trace_pipe is readable by current user"))
            else:
                checks.append(StatusCheck("WARN", "trace_pipe is not readable by current user"))
        else:
            checks.append(StatusCheck("MISS", f"isolated instance not found: {instance_dir}"))
    else:
        checks.append(
            StatusCheck(
                "MISS",
                "tracefs not mounted at /sys/kernel/tracing or /sys/kernel/debug/tracing",
            )
        )

    if paths.udev_rule_file.exists():
        checks.append(StatusCheck("OK", f"udev rule installed: {paths.udev_rule_file}"))
    else:
        checks.append(StatusCheck("INFO", f"udev rule not installed ({paths.udev_rule_file})"))

    if paths.systemd_unit_file.exists() and paths.modules_load_file.exists():
        checks.append(
            StatusCheck("OK", f"boot persistence enabled: {paths.systemd_unit_file}")
        )
    else:
        checks.append(
            StatusCheck(
                "INFO",
                "boot persistence not enabled (re-run with --persist to survive reboots)",
            )
        )

    return checks
