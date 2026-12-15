"""Unit tests for uscap.capture (clock, merger, usbmon, ftrace, netlink, session)."""

from __future__ import annotations

import fcntl
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from uscap.capture import (
    USBMON_HEADER_STRUCT,
    CaptureConfig,
    CaptureError,
    CaptureSession,
    ClockCalibrator,
    FtraceScsiParser,
    MonotonicMerger,
    RawEvent,
    UsbmonDecoder,
    pack_usbmon_packet,
    parse_uevent_message,
)
from uscap.cli import app
from uscap.models import Phase, StorageDevice
from uscap.parser import parse_hex_bytes


def test_clock_calibrator_converts_realtime_to_monotonic_and_handles_ntp_step() -> None:
    # Simulated monotonic clock vs realtime clock (offset = mono - real)
    mono_ns = 1_000_000_000_000  # 1,000,000,000 us
    real_ns = 1_700_000_000_000_000_000  # 1,700,000,000,000,000 us

    def fake_clock(clock_id: int) -> int:
        import time

        if clock_id == time.CLOCK_MONOTONIC:
            return mono_ns
        return real_ns

    cal = ClockCalibrator(clock_gettime_ns=fake_clock, recalibrate_interval_sec=5.0)
    # Convert a usbmon timestamp equal to real_ns -> should equal mono_ns // 1000
    ts_sec = (real_ns // 1_000_000_000)
    ts_usec = (real_ns % 1_000_000_000) // 1000
    assert cal.usbmon_to_mono_us(ts_sec, ts_usec) == mono_ns // 1000

    # Small drift (< 500 us) after 6s does NOT trigger jittery re-anchor
    mono_ns += 6_000_000_000
    real_ns += 6_000_200_000  # +200 us drift
    old_offset = cal.offset_us
    cal.maybe_recalibrate()
    assert cal.offset_us == old_offset

    # Large NTP step (+2000 us) after another 6s DOES re-anchor
    mono_ns += 6_000_000_000
    real_ns += 6_002_000_000
    cal.maybe_recalibrate()
    assert cal.offset_us != old_offset
    ts_sec2 = real_ns // 1_000_000_000
    ts_usec2 = (real_ns % 1_000_000_000) // 1000
    assert cal.usbmon_to_mono_us(ts_sec2, ts_usec2) == mono_ns // 1000


def test_monotonic_merger_reorders_out_of_order_events_and_computes_deltas() -> None:
    merger = MonotonicMerger(reorder_window_ms=5.0)

    # Feed events arriving out of order across USB and SCSI threads
    e_scsi_done = RawEvent(
        ts_us=10_003_000,
        layer="SCSI",
        dev="2:0:0:0",
        phase=Phase.OK,
        raw_hex="00",
        full_len=1,
        desc="GOOD",
    )
    e_cdb = RawEvent(
        ts_us=10_000_000,
        layer="SCSI",
        dev="2:0:0:0",
        phase=Phase.CDB,
        raw_hex="28 00 00 00 01 00 00 00 08 00",
        full_len=10,
        desc="READ(10)",
    )
    e_cbw = RawEvent(
        ts_us=10_000_250,
        layer="USB",
        dev="1.12",
        phase=Phase.OUT,
        raw_hex="55 53 42 43",
        full_len=31,
        desc="CBW READ(10)",
        ep="EP2 OUT",
        tag=1,
    )
    # Later event beyond the 5ms window pushes earlier packets out in monotonic order
    e_later = RawEvent(
        ts_us=10_010_000,
        layer="USB",
        dev="1.12",
        phase=Phase.IN,
        raw_hex="55 53 42 53",
        full_len=13,
        desc="CSW Command Passed",
        ep="EP1 IN",
        tag=1,
    )

    emitted = []
    for ev in (e_scsi_done, e_cdb, e_cbw, e_later):
        emitted.extend(merger.push(ev))

    # First 3 events should already be drained (ts <= 10_010_000 - 5_000)
    assert [p.phase for p in emitted] == [Phase.CDB, Phase.OUT, Phase.OK]
    assert [p.seq for p in emitted] == [1, 2, 3]
    assert emitted[0].rel_us == 0.0
    assert emitted[0].delta_us == 0.0
    assert emitted[1].rel_us == 250.0
    assert emitted[1].delta_us == 250.0
    assert emitted[2].rel_us == 3000.0
    assert emitted[2].delta_us == 2750.0

    # Flush drains remaining buffered event(s) cleanly
    tail = merger.flush_all()
    assert len(tail) == 1
    assert tail[0].seq == 4
    assert tail[0].rel_us == 10_000.0
    assert tail[0].delta_us == 7000.0


def test_monotonic_merger_never_emits_negative_delta_on_late_event() -> None:
    merger = MonotonicMerger(reorder_window_ms=5.0)

    # First two events drain normally (high-water ts = 10_020_000)
    emitted = merger.push(
        RawEvent(
            ts_us=10_000_000,
            layer="USB",
            dev="2.4",
            phase=Phase.OUT,
            raw_hex="55 53 42 43",
            full_len=31,
            desc="CBW",
        )
    )
    emitted.extend(
        merger.push(
            RawEvent(
                ts_us=10_020_000,
                layer="USB",
                dev="2.4",
                phase=Phase.IN,
                raw_hex="55 53 42 53",
                full_len=13,
                desc="CSW",
            )
        )
    )
    # Drain both via wall clock advancing past window
    emitted.extend(merger.drain_ready(10_030_000))
    assert len(emitted) == 2
    assert emitted[0].delta_us == 0.0
    assert emitted[1].delta_us == 20_000.0

    # Late ftrace event arrives AFTER the window with an older ts_us (9_999_500 < first_ts!)
    late_out = merger.push(
        RawEvent(
            ts_us=9_999_500,
            layer="SCSI",
            dev="2:0:0:0",
            phase=Phase.CDB,
            raw_hex="28 00 00 00 00 00 00 00 08 00",
            full_len=10,
            desc="READ(10)",
        )
    )
    assert len(late_out) == 1
    assert late_out[0].delta_us >= 0.0
    assert late_out[0].rel_us >= 0.0
    assert late_out[0].details["late_arrival_us"] == "20500"

    # Next normal event computes delta from high-water mark (10_020_000), NOT rolled back!
    next_out = merger.push(
        RawEvent(
            ts_us=10_025_000,
            layer="USB",
            dev="2.4",
            phase=Phase.OUT,
            raw_hex="55 53 42 43",
            full_len=31,
            desc="CBW2",
        )
    )
    next_out.extend(merger.flush_all())
    assert len(next_out) == 1
    assert next_out[0].delta_us == 5_000.0


def _zero_offset_calibrator() -> ClockCalibrator:
    return ClockCalibrator(clock_gettime_ns=lambda _cid: 0)


def test_usbmon_header_struct_is_64_bytes() -> None:
    assert USBMON_HEADER_STRUCT.size == 64


def test_usbmon_bot_sc_merge_stall_clear_halt_csw_fail_and_auto_sense_preservation() -> None:
    cal = _zero_offset_calibrator()
    dec = UsbmonDecoder(
        bus=1,
        addr=12,
        protocol="BOT",
        snaplen=8,  # Deliberately tiny snaplen to verify headers & REQUEST SENSE are NOT truncated
        calibrator=cal,
    )

    # 1. CBW (31B READ(10), tag=42): Submit S carries OUT payload, Complete C finishes it
    cbw = parse_hex_bytes(
        "55 53 42 43 2a 00 00 00 00 10 00 00 80 00 0a "
        "28 00 00 00 01 00 00 00 08 00 00 00 00 00 00 00"
    )
    assert dec.feed_packet(
        pack_usbmon_packet(
            urb_id=101,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x02,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=100,
            length=31,
            data=cbw,
        )
    ) == []
    ev_cbw = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=101,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x02,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=160,
            status=0,
            length=31,
            data=b"",
        )
    )
    assert len(ev_cbw) == 1
    assert ev_cbw[0].phase is Phase.OUT
    assert ev_cbw[0].tag == 42
    assert ev_cbw[0].full_len == 31
    assert len(ev_cbw[0].raw_hex.split()) == 31  # CBW MUST NOT be truncated by snaplen=8!
    assert ev_cbw[0].details["urb_latency_us"] == "60"

    # 2. Data-IN STALL (-32 EPIPE) -> USTS inheriting tag=42
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=102,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=200,
            length=4096,
        )
    )
    ev_stall = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=102,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=280,
            status=-32,
            length=0,
        )
    )
    assert len(ev_stall) == 1
    assert ev_stall[0].phase is Phase.USTS
    assert ev_stall[0].is_error is True
    assert ev_stall[0].tag == 42
    assert "EPIPE (STALL)" in ev_stall[0].desc

    # 3. EP0 CLEAR_FEATURE(ENDPOINT_HALT) on EP1 IN -> CTL (8B setup preserved)
    setup_clear = parse_hex_bytes("02 01 00 00 81 00 00 00")
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=103,
            ev_type=ord("S"),
            xfer_type=2,
            epnum=0x00,
            devnum=12,
            busnum=1,
            flag_setup=0,
            ts_sec=10,
            ts_usec=300,
            setup=setup_clear,
        )
    )
    ev_ctl = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=103,
            ev_type=ord("C"),
            xfer_type=2,
            epnum=0x00,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=350,
            status=0,
        )
    )
    assert len(ev_ctl) == 1
    assert ev_ctl[0].phase is Phase.CTL
    assert "CLEAR_FEATURE(ENDPOINT_HALT)" in ev_ctl[0].desc
    assert len(ev_ctl[0].raw_hex.split()) == 8

    # 4. CSW (13B Command Failed, bCSWStatus=0x01) -> SPSTS (is_error=True, not truncated)
    csw_fail = parse_hex_bytes("55 53 42 53 2a 00 00 00 00 10 00 00 01")
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=104,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=400,
            length=13,
        )
    )
    ev_csw = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=104,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=440,
            status=0,
            length=13,
            data=csw_fail,
        )
    )
    assert len(ev_csw) == 1
    assert ev_csw[0].phase is Phase.SPSTS
    assert ev_csw[0].is_error is True
    assert len(ev_csw[0].raw_hex.split()) == 13

    # 5. BOT Auto-Sense: CBW REQUEST SENSE (0x03) -> 18B Bulk-IN Sense payload MUST NOT truncate!
    cbw_rs = parse_hex_bytes(
        "55 53 42 43 2b 00 00 00 12 00 00 00 80 00 06 "
        "03 00 00 00 12 00 00 00 00 00 00 00 00 00 00 00"
    )
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=105,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x02,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=500,
            length=31,
            data=cbw_rs,
        )
    )
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=105,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x02,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=520,
            length=31,
        )
    )
    sense_18 = parse_hex_bytes("70 00 02 00 00 00 00 0a 00 00 00 00 3a 00 00 00 00 00")
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=106,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=530,
            length=18,
        )
    )
    ev_sense = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=106,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=580,
            length=18,
            data=sense_18,
        )
    )
    assert len(ev_sense) == 1
    assert ev_sense[0].phase is Phase.SENSE
    assert ev_sense[0].is_error is True
    assert len(ev_sense[0].raw_hex.split()) == 18  # Preserved despite snaplen=8!
    assert "MEDIUM NOT PRESENT" in ev_sense[0].desc


def test_usbmon_snaplen_truncates_bulk_data_and_flushes_orphan_submit() -> None:
    dec = UsbmonDecoder(
        bus=1, addr=12, protocol="BOT", snaplen=8, calibrator=_zero_offset_calibrator()
    )

    # Bulk-IN data stage (64B) truncated to snaplen=8, full_len=64
    payload = bytes(range(64))
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=201,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=20,
            ts_usec=100,
            length=64,
        )
    )
    ev_in = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=201,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=20,
            ts_usec=200,
            length=64,
            data=payload,
        )
    )
    assert len(ev_in) == 1
    assert ev_in[0].phase is Phase.IN
    assert ev_in[0].full_len == 64
    assert len(ev_in[0].raw_hex.split()) == 8

    # Uncompleted orphan S flushed as pending on stop
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=202,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x02,
            devnum=12,
            busnum=1,
            ts_sec=20,
            ts_usec=500,
            length=31,
            data=b"\x01\x02\x03\x04",
        )
    )
    orphans = dec.flush_pending_submits()
    assert len(orphans) == 1
    assert orphans[0].details["urb_state"] == "pending"
    assert orphans[0].is_error is True


def test_usbmon_uasp_good_sense_iu_not_error_and_bot_reset_is_reset_phase() -> None:
    dec = UsbmonDecoder(
        bus=2, addr=7, protocol="UASP", snaplen=8, calibrator=_zero_offset_calibrator()
    )

    # Good UASP Sense IU (16B): MUST NOT be truncated and MUST NOT be error
    good_iu = parse_hex_bytes("03 00 00 09 00 00 00 00 00 00 00 00 00 00 00 00")
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=301,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x82,
            devnum=7,
            busnum=2,
            ts_sec=30,
            ts_usec=100,
            length=16,
        )
    )
    ev = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=301,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x82,
            devnum=7,
            busnum=2,
            ts_sec=30,
            ts_usec=140,
            length=16,
            data=good_iu,
        )
    )
    assert len(ev) == 1
    assert ev[0].phase is Phase.IN
    assert ev[0].is_error is False
    assert ev[0].tag == 9
    assert len(ev[0].raw_hex.split()) == 16

    # BOT Mass Storage Reset on EP0 -> Phase.RESET
    reset_setup = parse_hex_bytes("21 ff 00 00 00 00 00 00")
    dec.feed_packet(
        pack_usbmon_packet(
            urb_id=302,
            ev_type=ord("S"),
            xfer_type=2,
            epnum=0x00,
            devnum=7,
            busnum=2,
            flag_setup=0,
            ts_sec=30,
            ts_usec=200,
            setup=reset_setup,
        )
    )
    ev_rst = dec.feed_packet(
        pack_usbmon_packet(
            urb_id=302,
            ev_type=ord("C"),
            xfer_type=2,
            epnum=0x00,
            devnum=7,
            busnum=2,
            ts_sec=30,
            ts_usec=260,
        )
    )
    assert len(ev_rst) == 1
    assert ev_rst[0].phase is Phase.RESET
    assert ev_rst[0].is_error is True


def test_ftrace_scsi_parser_linux_7_0_events_and_multi_lun_filter() -> None:
    parser = FtraceScsiParser(target_host=2, target_lun="2:0:0:1")

    # Wrong LUN (2:0:0:0) -> filtered out!
    line_other_lun = (
        "kworker/u8:1-412 [001] ..... 12345.100000: scsi_dispatch_cmd_start: "
        "host_no=2 channel=0 id=0 lun=0 data_sgl=1 prot_sgl=0 prot_op=SCSI_PROT_NORMAL "
        "driver_tag=7 scheduler_tag=-1 cmnd=(TEST_UNIT_READY raw=00 00 00 00 00 00)"
    )
    assert parser.parse_line(line_other_lun) == []

    # Matching LUN start (2:0:0:1) -> CDB
    line_start = (
        "sg_test-999 [002] ..... 12345.200000: scsi_dispatch_cmd_start: "
        "host_no=2 channel=0 id=0 lun=1 data_sgl=1 prot_sgl=0 prot_op=SCSI_PROT_NORMAL "
        "driver_tag=14 scheduler_tag=-1 "
        "cmnd=(READ_10 lba=256 txlen=8 protect=0 raw=28 00 00 00 01 00 00 00 08 00)"
    )
    evs = parser.parse_line(line_start)
    assert len(evs) == 1
    assert evs[0].phase is Phase.CDB
    assert evs[0].ts_us == 12_345_200_000
    assert evs[0].dev == "2:0:0:1"
    assert evs[0].tag == 14
    assert "READ(10)" in evs[0].desc

    # Matching LUN done GOOD -> ok
    line_ok = (
        "kworker/2:0-55 [002] ..... 12345.200500: scsi_dispatch_cmd_done: "
        "host_no=2 channel=0 id=0 lun=1 data_sgl=1 prot_sgl=0 prot_op=SCSI_PROT_NORMAL "
        "driver_tag=14 scheduler_tag=-1 "
        "cmnd=(READ_10 lba=256 txlen=8 protect=0 raw=28 00 00 00 01 00 00 00 08 00) "
        "result=(driver=DRIVER_OK host=DID_OK message=COMMAND_COMPLETE status=SAM_STAT_GOOD) "
        "sense=(key=0x0 asc=0x0 ascq=0x0)"
    )
    evs_ok = parser.parse_line(line_ok)
    assert len(evs_ok) == 1
    assert evs_ok[0].phase is Phase.OK
    assert evs_ok[0].is_error is False

    # Matching LUN done CHECK CONDITION with sense=(key=0x2 asc=0x3a ascq=0x0) -> SCSI + SENSE
    line_cc = (
        "kworker/2:0-55 [002] ..... 12345.201000: scsi_dispatch_cmd_done: "
        "host_no=2 channel=0 id=0 lun=1 data_sgl=0 prot_sgl=0 prot_op=SCSI_PROT_NORMAL "
        "driver_tag=15 scheduler_tag=-1 cmnd=(TEST_UNIT_READY raw=00 00 00 00 00 00) "
        "result=(driver=DRIVER_OK host=DID_OK message=COMMAND_COMPLETE "
        "status=SAM_STAT_CHECK_CONDITION) sense=(key=0x2 asc=0x3a ascq=0x0)"
    )
    evs_cc = parser.parse_line(line_cc)
    assert [e.phase for e in evs_cc] == [Phase.SCSI, Phase.SENSE]
    assert all(e.is_error for e in evs_cc)
    assert "MEDIUM NOT PRESENT" in evs_cc[1].desc
    assert evs_cc[1].details["source"] == "ftrace"

    # Timeout -> SSTS
    line_to = (
        "kworker/2:0-55 [002] ..... 12345.300000: scsi_dispatch_cmd_timeout: "
        "host_no=2 channel=0 id=0 lun=1 data_sgl=0 prot_sgl=0 prot_op=SCSI_PROT_NORMAL "
        "driver_tag=16 scheduler_tag=-1 cmnd=(READ_10 raw=28 00 00 00 00 00 00 00 08 00) "
        "result=(driver=DRIVER_OK host=DID_TIME_OUT message=COMMAND_COMPLETE status=SAM_STAT_GOOD) "
        "sense=(key=0x0 asc=0x0 ascq=0x0)"
    )
    evs_to = parser.parse_line(line_to)
    assert len(evs_to) == 1
    assert evs_to[0].phase is Phase.SSTS
    assert evs_to[0].is_error is True

    # Error -> SSTS
    line_err = (
        "kworker/2:0-55 [002] ..... 12345.400000: scsi_dispatch_cmd_error: "
        "host_no=2 channel=0 id=0 lun=1 data_sgl=0 prot_sgl=0 prot_op=SCSI_PROT_NORMAL "
        "driver_tag=17 scheduler_tag=-1 cmnd=(READ_10 raw=28 00 00 00 00 00 00 00 08 00) "
        "rtn=SCSI_MLQUEUE_DEVICE_BUSY"
    )
    evs_err = parser.parse_line(line_err)
    assert len(evs_err) == 1
    assert evs_err[0].phase is Phase.SSTS
    assert "SCSI_MLQUEUE_DEVICE_BUSY" in evs_err[0].desc

    # EH wakeup -> RESET
    line_eh = "scsi_eh_2-88 [002] ..... 12345.500000: scsi_eh_wakeup: host_no=2"
    evs_eh = parser.parse_line(line_eh)
    assert len(evs_eh) == 1
    assert evs_eh[0].phase is Phase.RESET
    assert evs_eh[0].is_error is True


def test_parse_uevent_message_detects_target_pnp_remove() -> None:
    msg = (
        b"remove@/devices/pci0000:00/0000:00:14.0/usb1/1-2\x00"
        b"ACTION=remove\x00"
        b"DEVPATH=/devices/pci0000:00/0000:00:14.0/usb1/1-2\x00"
        b"SUBSYSTEM=usb\x00"
        b"DEVTYPE=usb_device\x00"
    )
    ev, is_target_remove = parse_uevent_message(
        msg,
        target_port_path="1-2",
        target_dev_id="1.12",
        ts_us=500_000,
    )
    assert ev is not None
    assert ev.phase is Phase.PNP
    assert ev.layer == "SYS"
    assert ev.is_error is True
    assert is_target_remove is True

    # Unrelated USB device event is ignored
    other = (
        b"add@/devices/pci0000:00/usb1/1-9\x00"
        b"ACTION=add\x00DEVPATH=/devices/pci0000:00/usb1/1-9\x00SUBSYSTEM=usb\x00"
    )
    ev2, rem2 = parse_uevent_message(
        other, target_port_path="1-2", target_dev_id="1.12", ts_us=500_100
    )
    assert ev2 is None
    assert rem2 is False


def test_capture_session_flock_trace_lifecycle_jsonl_0600_and_pnp_stop(tmp_path: Path) -> None:
    # Prepare fake isolated tracefs instance dir
    trace_dir = tmp_path / "instances" / "uscap"
    trace_dir.mkdir(parents=True)
    (trace_dir / "trace").write_text("stale historical trace line\n", encoding="utf-8")
    (trace_dir / "tracing_on").write_text("0\n", encoding="utf-8")
    (trace_dir / "trace_pipe").write_text("", encoding="utf-8")
    lock_path = tmp_path / "uscap.lock"
    jsonl_path = tmp_path / "cap.jsonl"

    target_dev = StorageDevice(
        vid="0781",
        pid="5583",
        bus=1,
        addr=12,
        port_path="1-2",
        protocol="BOT",
        driver="usb-storage",
        scsi_host=2,
        scsi_luns=["2:0:0:0"],
        sd_nodes=["/dev/sda"],
        sg_nodes=["/dev/sg0"],
    )

    class FakeWorker:
        def __init__(self, events: list[RawEvent], trigger_remove: bool = False) -> None:
            self._events = events
            self._trigger_remove = trigger_remove
            self.opened = False
            self.closed = False

        def open(self) -> None:
            self.opened = True

        def read_dropped(self) -> int:
            return 0

        def run_loop(self, stop_event, on_event, on_remove=None) -> None:
            for ev in self._events:
                on_event(ev)
            if self._trigger_remove and on_remove is not None:
                on_remove()

        def close(self) -> None:
            self.closed = True

    usb_ev = RawEvent(
        ts_us=2_000_200,
        layer="USB",
        dev="1.12",
        ep="EP2 OUT",
        tag=1,
        phase=Phase.OUT,
        raw_hex="55 53 42 43",
        full_len=31,
        desc="CBW READ(10)",
    )
    scsi_ev = RawEvent(
        ts_us=2_000_000,
        layer="SCSI",
        dev="2:0:0:0",
        tag=1,
        phase=Phase.CDB,
        raw_hex="28 00 00 00 00 00 00 00 08 00",
        full_len=10,
        desc="READ(10)",
    )
    pnp_ev = RawEvent(
        ts_us=2_005_000,
        layer="SYS",
        dev="1.12",
        phase=Phase.PNP,
        raw_hex="",
        full_len=0,
        desc="PNP remove (usb 1-2)",
        is_error=True,
    )

    cfg = CaptureConfig(
        dev="1.12",
        snaplen=64,
        reorder_window_ms=1.0,
        jsonl_path=jsonl_path,
        trace_dir=trace_dir,
        lock_path=lock_path,
    )
    session = CaptureSession(
        cfg,
        device_scanner=lambda: [target_dev],
        usb_worker=FakeWorker([usb_ev]),
        scsi_worker=FakeWorker([scsi_ev]),
        pnp_worker=FakeWorker([pnp_ev], trigger_remove=True),
    )

    session.start()
    # trace buffer cleared on start
    assert (trace_dir / "trace").read_text(encoding="utf-8") == ""

    # Wait briefly for PNP remove auto-stop and call stop()
    stats = session.stop()
    assert (trace_dir / "tracing_on").read_text(encoding="utf-8").strip() == "0"
    assert stats.total_packets == 3
    assert stats.stopped_by_pnp_remove is True

    pkts = session.snapshot()
    assert [p.phase for p in pkts] == [Phase.CDB, Phase.OUT, Phase.PNP]
    assert pkts[0].rel_us == 0.0
    assert pkts[1].delta_us == 200.0

    # JSONL spillover file has 0600 permissions and 3 lines
    mode = stat.S_IMODE(jsonl_path.stat().st_mode)
    assert mode == 0o600
    assert len(jsonl_path.read_text(encoding="utf-8").splitlines()) == 3


def test_capture_session_flock_rejects_concurrent_session(tmp_path: Path) -> None:
    lock_path = tmp_path / "uscap.lock"
    holder = open(lock_path, "a+")
    fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        target_dev = StorageDevice(
            vid="0781", pid="5583", bus=1, addr=12, port_path="1-2", scsi_host=2
        )
        cfg = CaptureConfig(dev="1.12", lock_path=lock_path)
        session = CaptureSession(cfg, device_scanner=lambda: [target_dev])
        with pytest.raises(CaptureError, match="already running"):
            session.start()
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_cli_cap_requires_dev_option() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["cap"])
    assert res.exit_code != 0
    assert "--dev" in res.output


def test_usbmon_default_snaplen_is_full_and_ring_scales_to_8mb() -> None:
    from uscap.capture import UsbmonKernelReader

    cal = ClockCalibrator(clock_gettime_ns=lambda _: 1_000_000_000)
    dec_full = UsbmonDecoder(bus=1, addr=12, protocol="BOT", calibrator=cal)
    assert dec_full.snaplen is None

    # 4096B Bulk IN payload must be preserved in full when snaplen=None
    payload = bytes(i & 0xFF for i in range(4096))
    dec_full.feed_packet(
        pack_usbmon_packet(
            urb_id=901,
            ev_type=ord("S"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=100,
            length=4096,
        )
    )
    evs = dec_full.feed_packet(
        pack_usbmon_packet(
            urb_id=901,
            ev_type=ord("C"),
            xfer_type=3,
            epnum=0x81,
            devnum=12,
            busnum=1,
            ts_sec=10,
            ts_usec=300,
            length=4096,
            data=payload,
        )
    )
    assert len(evs) == 1
    assert evs[0].phase is Phase.IN
    assert evs[0].full_len == 4096
    assert len(evs[0].raw_hex.split()) == 4096

    reader_full = UsbmonKernelReader(bus=1, decoder=dec_full)
    assert reader_full.ring_size_bytes == 8 * 1024 * 1024
    assert reader_full.fetch_cap_bytes == 2 * 1024 * 1024

    dec_capped = UsbmonDecoder(bus=1, addr=12, protocol="BOT", snaplen=64, calibrator=cal)
    reader_capped = UsbmonKernelReader(bus=1, decoder=dec_capped)
    assert reader_capped.ring_size_bytes == 2 * 1024 * 1024
    assert reader_capped.fetch_cap_bytes == 512


def test_capture_session_enforces_max_buffer_bytes_budget(tmp_path: Path) -> None:
    target_dev = StorageDevice(
        vid="0781", pid="5583", bus=1, addr=12, port_path="1-2", scsi_host=2
    )
    large_hex = " ".join(["aa"] * 1000)  # ~3000 bytes raw_hex per packet
    usb_events = [
        RawEvent(
            ts_us=1_000 + i * 100,
            layer="USB",
            dev="1.12",
            ep="EP1 IN",
            phase=Phase.IN,
            raw_hex=large_hex,
            full_len=1000,
            desc="IN (1000B)",
        )
        for i in range(10)
    ]

    class _FakeWorker:
        def __init__(self, events: list[RawEvent]) -> None:
            self._events = events

        def open(self) -> None:
            pass

        def read_dropped(self) -> int:
            return 0

        def run_loop(self, stop_event, on_event) -> None:
            for ev in self._events:
                on_event(ev)
            stop_event.wait(timeout=0.05)

        def close(self) -> None:
            pass

    cfg = CaptureConfig(
        dev="1.12",
        max_buffer=50_000,
        max_buffer_bytes=10_000,  # fits ~3 packets of ~3256B each
        reorder_window_ms=1.0,
        enable_pnp=False,
        lock_path=tmp_path / "budget.lock",
    )
    session = CaptureSession(
        cfg,
        device_scanner=lambda: [target_dev],
        usb_worker=_FakeWorker(usb_events),
        scsi_worker=_FakeWorker([]),
    )
    session.start()
    session.wait_until_stopped(timeout=0.05)
    stats = session.stop()

    assert stats.total_packets == 10
    kept = session.snapshot()
    assert 1 <= len(kept) <= 3
    assert kept[-1].seq == 10


def test_usbmon_kernel_reader_opens_nonblocking_and_exposes_cached_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from uscap.capture import UsbmonKernelReader

    opened_flags: list[int] = []

    def fake_open(_path: str, flags: int) -> int:
        opened_flags.append(flags)
        return 99

    def fake_ioctl(_fd: int, _req: int, _arg: object = 0, _mut: bool = False) -> int:
        return 0

    monkeypatch.setattr("uscap.capture.os.open", fake_open)
    monkeypatch.setattr("uscap.capture.os.close", lambda _fd: None)
    monkeypatch.setattr("uscap.capture.fcntl.ioctl", fake_ioctl)

    cal = ClockCalibrator(clock_gettime_ns=lambda _: 1_000_000_000)
    dec = UsbmonDecoder(bus=1, addr=12, protocol="BOT", calibrator=cal)
    reader = UsbmonKernelReader(bus=1, decoder=dec)
    reader.open()
    try:
        assert len(opened_flags) == 1
        assert bool(opened_flags[0] & os.O_NONBLOCK)
        assert reader.cached_dropped == 0
    finally:
        reader.close()




