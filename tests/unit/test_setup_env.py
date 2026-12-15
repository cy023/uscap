"""Unit tests for uscap.setup_env, root auto-bootstrap, and `uscap setup` CLI."""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from typer.testing import CliRunner

from uscap.capture import CaptureConfig, CaptureError, CaptureSession
from uscap.cli import app
from uscap.models import StorageDevice
from uscap.setup_env import (
    SCSI_EVENTS,
    SYSTEMD_UNIT_NAME,
    SetupError,
    SetupPaths,
    collect_status,
    ensure_root_runtime_ready,
    setup_environment,
    teardown_environment,
)


def _prepare_mock_tracefs(tmp_path: Path, *, with_instance_files: bool = True) -> SetupPaths:
    tracefs = tmp_path / "sys" / "kernel" / "tracing"
    (tracefs / "instances").mkdir(parents=True)
    # Global files that must NEVER be modified by uscap setup
    (tracefs / "trace_clock").write_text("[local] global mono\n", encoding="utf-8")
    (tracefs / "tracing_on").write_text("1\n", encoding="utf-8")

    if with_instance_files:
        inst = tracefs / "instances" / "uscap"
        inst.mkdir(parents=True)
        (inst / "trace_clock").write_text("[local] global mono\n", encoding="utf-8")
        (inst / "tracing_on").write_text("1\n", encoding="utf-8")
        (inst / "buffer_percent").write_text("50\n", encoding="utf-8")
        (inst / "trace").write_text("", encoding="utf-8")
        (inst / "trace_pipe").write_text("", encoding="utf-8")
        for ev in SCSI_EVENTS:
            ev_dir = inst / "events" / "scsi" / ev
            ev_dir.mkdir(parents=True)
            (ev_dir / "enable").write_text("0\n", encoding="utf-8")

    dev_dir = tmp_path / "dev"
    dev_dir.mkdir(parents=True)
    return SetupPaths(
        tracefs_candidates=(tracefs,),
        dev_dir=dev_dir,
        udev_rule_file=tmp_path / "etc" / "udev" / "rules.d" / "99-uscap.rules",
        modules_load_file=tmp_path / "etc" / "modules-load.d" / "uscap.conf",
        systemd_unit_file=tmp_path / "etc" / "systemd" / "system" / SYSTEMD_UNIT_NAME,
    )


def _ok_proc(cmd: Sequence[str], stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(cmd), 0, stdout=stdout, stderr="")


def test_setup_environment_requires_root(tmp_path: Path) -> None:
    paths = _prepare_mock_tracefs(tmp_path)
    with pytest.raises(SetupError, match="root privileges"):
        setup_environment(paths=paths, geteuid=lambda: 1000)


def test_setup_environment_isolated_tracefs_udev_and_persist(tmp_path: Path) -> None:
    paths = _prepare_mock_tracefs(tmp_path, with_instance_files=True)
    my_gid = os.getgid()
    group_created = False
    recorded_cmds: list[list[str]] = []

    def fake_gid(_name: str) -> int | None:
        return my_gid if group_created else None

    def fake_run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        nonlocal group_created
        cmd_list = list(cmd)
        recorded_cmds.append(cmd_list)
        if cmd_list[:2] == ["groupadd", "--system"]:
            group_created = True
        elif cmd_list == ["modprobe", "usbmon"]:
            (paths.dev_dir / "usbmon0").write_bytes(b"")
            (paths.dev_dir / "usbmon1").write_bytes(b"")
        return _ok_proc(cmd_list)

    messages = setup_environment(
        user="tester",
        install_udev=True,
        persist=True,
        uscap_exe="/usr/local/bin/uscap",
        paths=paths,
        run_cmd=fake_run,
        geteuid=lambda: 0,
        group_gid_resolver=fake_gid,
        which=lambda name: f"/usr/bin/{name}",
    )

    assert any("Created system group 'uscap'" in m for m in messages)
    assert any("Added user 'tester'" in m for m in messages)
    assert any("Enabled boot persistence unit" in m for m in messages)

    # Global tracefs files must stay untouched
    tracefs_root = paths.tracefs_candidates[0]
    assert (tracefs_root / "trace_clock").read_text(encoding="utf-8") == "[local] global mono\n"
    assert (tracefs_root / "tracing_on").read_text(encoding="utf-8") == "1\n"

    # Isolated instance configured properly
    inst = tracefs_root / "instances" / "uscap"
    assert (inst / "trace_clock").read_text(encoding="utf-8") == "mono\n"
    assert (inst / "tracing_on").read_text(encoding="utf-8") == "0\n"
    assert (inst / "buffer_percent").read_text(encoding="utf-8") == "0\n"
    for ev in SCSI_EVENTS:
        assert (inst / "events" / "scsi" / ev / "enable").read_text(encoding="utf-8") == "1\n"

    # Permissions check
    assert stat.S_IMODE((paths.dev_dir / "usbmon0").stat().st_mode) == 0o640
    assert stat.S_IMODE((inst / "trace_pipe").stat().st_mode) == 0o640
    assert stat.S_IMODE((inst / "trace").stat().st_mode) == 0o660
    assert stat.S_IMODE((inst / "tracing_on").stat().st_mode) == 0o660
    assert stat.S_IMODE((inst / "trace_clock").stat().st_mode) == 0o440

    # udev & persistence files written
    assert 'GROUP="uscap", MODE="0640"' in paths.udev_rule_file.read_text(encoding="utf-8")
    assert "usbmon" in paths.modules_load_file.read_text(encoding="utf-8")
    unit_text = paths.systemd_unit_file.read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/bin/uscap setup --no-udev" in unit_text
    assert ["systemctl", "enable", SYSTEMD_UNIT_NAME] in recorded_cmds
    assert ["udevadm", "control", "--reload-rules"] in recorded_cmds


def test_teardown_removes_instance_and_persistence_files(tmp_path: Path) -> None:
    paths = _prepare_mock_tracefs(tmp_path, with_instance_files=False)
    inst = paths.tracefs_candidates[0] / "instances" / "uscap"
    inst.mkdir(parents=True)
    paths.modules_load_file.parent.mkdir(parents=True, exist_ok=True)
    paths.modules_load_file.write_text("usbmon\n", encoding="utf-8")
    paths.systemd_unit_file.parent.mkdir(parents=True, exist_ok=True)
    paths.systemd_unit_file.write_text("[Unit]\n", encoding="utf-8")

    cmds: list[list[str]] = []
    messages = teardown_environment(
        paths=paths,
        run_cmd=lambda c: (cmds.append(list(c)), _ok_proc(c))[1],
        geteuid=lambda: 0,
        which=lambda name: f"/usr/bin/{name}",
    )

    assert not inst.exists()
    assert not paths.systemd_unit_file.exists()
    assert not paths.modules_load_file.exists()
    assert ["systemctl", "disable", SYSTEMD_UNIT_NAME] in cmds
    assert any("Removed isolated tracefs instance" in m for m in messages)
    assert any("Removed boot persistence unit" in m for m in messages)


def test_collect_status_reports_ok_and_miss(tmp_path: Path) -> None:
    paths = _prepare_mock_tracefs(tmp_path, with_instance_files=False)
    miss_checks = collect_status(
        current_user="tester",
        paths=paths,
        run_cmd=lambda c: _ok_proc(c, stdout="Module Size Used by\n"),
        group_gid_resolver=lambda _: None,
        active_groups_fn=lambda: [],
    )
    levels = {c.message: c.level for c in miss_checks}
    assert any(c.level == "MISS" and "usbmon NOT loaded" in c.message for c in miss_checks)
    assert any(
        c.level == "MISS" and "isolated instance not found" in c.message
        for c in miss_checks
    )
    assert levels

    # Now populate healthy state
    paths2 = _prepare_mock_tracefs(tmp_path / "ok", with_instance_files=True)
    (paths2.dev_dir / "usbmon0").write_bytes(b"")
    (paths2.tracefs_candidates[0] / "instances" / "uscap" / "trace_clock").write_text(
        "local [mono] boot\n", encoding="utf-8"
    )
    paths2.udev_rule_file.parent.mkdir(parents=True, exist_ok=True)
    paths2.udev_rule_file.write_text("# ok\n", encoding="utf-8")
    paths2.modules_load_file.parent.mkdir(parents=True, exist_ok=True)
    paths2.modules_load_file.write_text("usbmon\n", encoding="utf-8")
    paths2.systemd_unit_file.parent.mkdir(parents=True, exist_ok=True)
    paths2.systemd_unit_file.write_text("[Unit]\n", encoding="utf-8")

    ok_checks = collect_status(
        current_user="tester",
        paths=paths2,
        run_cmd=lambda c: _ok_proc(c, stdout="usbmon 12345 0\n"),
        group_gid_resolver=lambda _: 999,
        active_groups_fn=lambda: [999],
    )
    assert all(c.level == "OK" for c in ok_checks)


def test_ensure_root_runtime_ready_noop_for_non_root_and_bootstraps_for_root(
    tmp_path: Path,
) -> None:
    paths = _prepare_mock_tracefs(tmp_path, with_instance_files=True)

    # Non-root -> strictly no-op
    ran = ensure_root_runtime_ready(
        paths=paths,
        run_cmd=lambda c: _ok_proc(c),
        geteuid=lambda: 1000,
        group_gid_resolver=lambda _: None,
    )
    assert ran is False
    assert (paths.tracefs_candidates[0] / "instances" / "uscap" / "trace_clock").read_text(
        encoding="utf-8"
    ) == "[local] global mono\n"

    # Root with unconfigured instance & missing usbmon -> auto-bootstraps
    cmds: list[list[str]] = []

    def fake_run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
        cmds.append(list(cmd))
        if list(cmd) == ["modprobe", "usbmon"]:
            (paths.dev_dir / "usbmon0").write_bytes(b"")
        return _ok_proc(cmd)

    ran = ensure_root_runtime_ready(
        paths=paths,
        run_cmd=fake_run,
        geteuid=lambda: 0,
        group_gid_resolver=lambda _: None,
    )
    assert ran is True
    assert ["modprobe", "usbmon"] in cmds
    inst = paths.tracefs_candidates[0] / "instances" / "uscap"
    assert (inst / "trace_clock").read_text(encoding="utf-8") == "mono\n"
    assert (inst / "buffer_percent").read_text(encoding="utf-8") == "0\n"
    assert (inst / "events" / "scsi" / SCSI_EVENTS[0] / "enable").read_text(
        encoding="utf-8"
    ) == "1\n"
    # Does NOT touch udev or systemd
    assert not paths.udev_rule_file.exists()
    assert not paths.systemd_unit_file.exists()

    # Second call when already ready -> fast no-op
    cmds.clear()
    ran_again = ensure_root_runtime_ready(
        paths=paths,
        run_cmd=fake_run,
        geteuid=lambda: 0,
        group_gid_resolver=lambda _: None,
    )
    assert ran_again is False
    assert cmds == []


def test_capture_session_invokes_root_bootstrap_and_wraps_setup_error(tmp_path: Path) -> None:
    dev = StorageDevice(
        vid="125f",
        pid="dc1a",
        bus=2,
        addr=5,
        port_path="2-1",
        usb_speed="5000",
        manufacturer="ADATA",
        product="Flash",
        serial="0001",
        interface_subclass="06",
        interface_protocol="50",
        driver="usb-storage",
        protocol="BOT",
        scsi_host=0,
        scsi_luns=["0:0:0:0"],
        sd_nodes=["/dev/sda"],
        sg_nodes=["/dev/sg0"],
    )

    called_with: list[Path | None] = []

    def failing_bootstrap(trace_dir: Path | None) -> bool:
        called_with.append(trace_dir)
        raise SetupError("mock modprobe failure")

    session = CaptureSession(
        CaptureConfig(dev="2.5", lock_path=tmp_path / "uscap.lock", enable_pnp=False),
        device_scanner=lambda: [dev],
        root_bootstrap=failing_bootstrap,
    )
    with pytest.raises(CaptureError, match="mock modprobe failure"):
        session.start()
    assert called_with == [None]


def test_cli_setup_status_and_flag_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()

    # Mutually exclusive flags
    res_bad = runner.invoke(app, ["setup", "--status", "--teardown"])
    assert res_bad.exit_code == 2

    # Non-root setup prints friendly error
    monkeypatch.setattr(
        "uscap.cli.setup_environment",
        lambda **_kw: (_ for _ in ()).throw(SetupError("requires root")),
    )
    res_err = runner.invoke(app, ["setup"])
    assert res_err.exit_code == 1
    assert "requires root" in res_err.stdout

    # Status check with all OK exits 0
    from uscap.setup_env import StatusCheck

    monkeypatch.setattr(
        "uscap.cli.collect_status",
        lambda: [StatusCheck("OK", "usbmon available"), StatusCheck("INFO", "persist off")],
    )
    res_ok = runner.invoke(app, ["setup", "--status"])
    assert res_ok.exit_code == 0
    assert "usbmon available" in res_ok.stdout


def test_resolve_exec_start_uses_executable_directly_when_frozen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from uscap.setup_env import _resolve_exec_start

    fake_bin = tmp_path / "uscap-linux-x86_64"
    fake_bin.write_bytes(b"")
    monkeypatch.setattr("uscap.setup_env.sys.frozen", True, raising=False)
    monkeypatch.setattr("uscap.setup_env.sys.executable", str(fake_bin))

    assert _resolve_exec_start() == str(fake_bin.resolve())

