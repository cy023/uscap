"""Dual-layer kernel capture engine (usbmon binary + isolated tracefs + AF_NETLINK PNP)."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import heapq
import mmap
import os
import re
import select
import socket
import struct
import threading
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Protocol

from uscap.device import DeviceResolutionError, resolve_device_selector, scan_storage_devices
from uscap.formatter import JsonlFormatter
from uscap.models import Layer, Phase, StorageDevice, TransportProtocol, UnifiedPacket
from uscap.parser import (
    decode_cbw,
    decode_cdb,
    decode_csw,
    decode_sense,
    decode_sense_tuple,
    decode_uasp_iu,
    decode_usb_errno,
    decode_usb_setup,
    format_endpoint,
    parse_hex_bytes,
)
from uscap.setup_env import SetupError, ensure_root_runtime_ready


@dataclass(slots=True)
class RawEvent:
    """Pre-merged event carrying a normalized CLOCK_MONOTONIC timestamp in microseconds."""

    ts_us: int
    layer: Layer
    dev: str
    phase: Phase
    raw_hex: str
    full_len: int
    desc: str
    ep: str | None = None
    tag: int | None = None
    details: dict[str, str] = field(default_factory=dict)
    is_error: bool = False


class ClockCalibrator:
    """Calibrate usbmon CLOCK_REALTIME timestamps onto CLOCK_MONOTONIC microseconds.

    Uses paired CLOCK_MONOTONIC / CLOCK_REALTIME sandwich sampling at startup and
    re-anchors smoothly only when an NTP step exceeds `drift_threshold_us`.
    """

    def __init__(
        self,
        *,
        clock_gettime_ns: Callable[[int], int] = time.clock_gettime_ns,
        recalibrate_interval_sec: float = 5.0,
        drift_threshold_us: int = 500,
    ) -> None:
        self._clock = clock_gettime_ns
        self._interval_ns = int(recalibrate_interval_sec * 1_000_000_000)
        self._drift_threshold_us = drift_threshold_us
        self._last_sample_mono_ns = 0
        self.offset_us = self._measure_offset_us()

    def _measure_offset_us(self) -> int:
        m1 = self._clock(time.CLOCK_MONOTONIC)
        r = self._clock(time.CLOCK_REALTIME)
        m2 = self._clock(time.CLOCK_MONOTONIC)
        self._last_sample_mono_ns = m2
        return ((m1 + m2) // 2 - r) // 1000

    def maybe_recalibrate(self) -> None:
        now_mono_ns = self._clock(time.CLOCK_MONOTONIC)
        if now_mono_ns - self._last_sample_mono_ns < self._interval_ns:
            return
        candidate = self._measure_offset_us()
        if abs(candidate - self.offset_us) > self._drift_threshold_us:
            self.offset_us = candidate

    def usbmon_to_mono_us(self, ts_sec: int, ts_usec: int) -> int:
        return (ts_sec * 1_000_000 + ts_usec) + self.offset_us

    def now_mono_us(self) -> int:
        return self._clock(time.CLOCK_MONOTONIC) // 1000


class MonotonicMerger:
    """Min-heap reordering window resolving cross-thread arrival jitter."""

    def __init__(self, *, reorder_window_ms: float = 25.0) -> None:
        self._window_us = int(reorder_window_ms * 1000.0)
        self._heap: list[tuple[int, int, RawEvent]] = []
        self._insert_counter = 0
        self._max_ts_us: int | None = None
        self._seq = 0
        self._first_ts_us: int | None = None
        self._high_water_ts_us: int | None = None

    def push(self, event: RawEvent) -> list[UnifiedPacket]:
        self._insert_counter += 1
        heapq.heappush(self._heap, (event.ts_us, self._insert_counter, event))
        if self._max_ts_us is None or event.ts_us > self._max_ts_us:
            self._max_ts_us = event.ts_us
        cutoff = self._max_ts_us - self._window_us
        return self._drain_until(cutoff)

    def drain_ready(self, now_mono_us: int) -> list[UnifiedPacket]:
        """Drain buffered events older than `now_mono_us - reorder_window`."""
        return self._drain_until(now_mono_us - self._window_us)

    def flush_all(self) -> list[UnifiedPacket]:
        """Flush every remaining buffered event in monotonic order."""
        out: list[UnifiedPacket] = []
        while self._heap:
            _, _, ev = heapq.heappop(self._heap)
            out.append(self._emit(ev))
        return out

    def _drain_until(self, cutoff_us: int) -> list[UnifiedPacket]:
        out: list[UnifiedPacket] = []
        while self._heap and self._heap[0][0] <= cutoff_us:
            _, _, ev = heapq.heappop(self._heap)
            out.append(self._emit(ev))
        return out

    def _emit(self, ev: RawEvent) -> UnifiedPacket:
        self._seq += 1
        details = ev.details
        if self._first_ts_us is None or self._high_water_ts_us is None:
            self._first_ts_us = ev.ts_us
            self._high_water_ts_us = ev.ts_us
            rel_us = 0.0
            delta_us = 0.0
        elif ev.ts_us < self._high_water_ts_us:
            # Event arrived later than the reordering window (or orphan submit on stop):
            # preserve diagnostic lag in details without emitting negative deltas or
            # rolling the monotonic watermark backwards.
            details["late_arrival_us"] = str(self._high_water_ts_us - ev.ts_us)
            rel_us = max(0.0, float(ev.ts_us - self._first_ts_us))
            delta_us = 0.0
        else:
            rel_us = float(ev.ts_us - self._first_ts_us)
            delta_us = float(ev.ts_us - self._high_water_ts_us)
            self._high_water_ts_us = ev.ts_us
        return UnifiedPacket(
            seq=self._seq,
            ts_us=ev.ts_us,
            rel_us=rel_us,
            delta_us=delta_us,
            layer=ev.layer,
            dev=ev.dev,
            ep=ev.ep,
            tag=ev.tag,
            phase=ev.phase,
            raw_hex=ev.raw_hex,
            full_len=ev.full_len,
            desc=ev.desc,
            details=details,
            is_error=ev.is_error,
        )


# ---------------------------------------------------------------------------
# Linux usbmon binary ABI (64-byte struct usbmon_packet, drivers/usb/mon/mon_bin.c)
# ---------------------------------------------------------------------------
USBMON_HEADER_STRUCT = struct.Struct("<QBBBBHbbqiiII8siiII")
assert USBMON_HEADER_STRUCT.size == 64

_XFER_ISO = 0
_XFER_INTR = 1
_XFER_CTRL = 2
_XFER_BULK = 3

# Linux _IOC encoding helpers (x86_64 / generic asm-generic/ioctl.h)
_IOC_NONE = 0
_IOC_WRITE = 1
_IOC_READ = 2
_MON_IOC_MAGIC = 0x92


def _ioc(direction: int, ioc_type: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ioc_type << 8) | nr


class _MonBinStats(ctypes.Structure):
    _fields_ = [("queued", ctypes.c_uint32), ("dropped", ctypes.c_uint32)]


class _MonBinGet(ctypes.Structure):
    _fields_ = [
        ("hdr", ctypes.c_void_p),
        ("data", ctypes.c_void_p),
        ("alloc", ctypes.c_size_t),
    ]


class _MonBinMfetch(ctypes.Structure):
    _fields_ = [
        ("offvec", ctypes.POINTER(ctypes.c_uint32)),
        ("nfetch", ctypes.c_uint32),
        ("nflush", ctypes.c_uint32),
    ]


MON_IOCG_STATS = _ioc(_IOC_READ, _MON_IOC_MAGIC, 3, ctypes.sizeof(_MonBinStats))
MON_IOCT_RING_SIZE = _ioc(_IOC_NONE, _MON_IOC_MAGIC, 4, 0)
MON_IOCQ_RING_SIZE = _ioc(_IOC_NONE, _MON_IOC_MAGIC, 5, 0)
MON_IOCX_MFETCH = _ioc(_IOC_READ | _IOC_WRITE, _MON_IOC_MAGIC, 7, ctypes.sizeof(_MonBinMfetch))
MON_IOCX_GETX = _ioc(_IOC_WRITE, _MON_IOC_MAGIC, 10, ctypes.sizeof(_MonBinGet))


@dataclass(slots=True, frozen=True)
class UsbmonHeader:
    urb_id: int
    ev_type: int
    xfer_type: int
    epnum: int
    devnum: int
    busnum: int
    flag_setup: int
    flag_data: int
    ts_sec: int
    ts_usec: int
    status: int
    length: int
    len_cap: int
    setup: bytes
    interval: int
    start_frame: int
    xfer_flags: int
    ndesc: int


def pack_usbmon_packet(
    *,
    urb_id: int,
    ev_type: int,
    xfer_type: int,
    epnum: int,
    devnum: int,
    busnum: int,
    ts_sec: int,
    ts_usec: int,
    status: int = 0,
    length: int = 0,
    flag_setup: int = ord("-"),
    flag_data: int = 0,
    setup: bytes = b"\x00" * 8,
    data: bytes = b"",
    interval: int = 0,
    start_frame: int = 0,
    xfer_flags: int = 0,
    ndesc: int = 0,
) -> bytes:
    """Pack a 64-byte usbmon_packet header + payload bytes (used for fixtures & testing)."""
    setup8 = (setup + b"\x00" * 8)[:8]
    hdr = USBMON_HEADER_STRUCT.pack(
        urb_id,
        ev_type,
        xfer_type,
        epnum,
        devnum,
        busnum,
        flag_setup,
        flag_data,
        ts_sec,
        ts_usec,
        status,
        length,
        len(data),
        setup8,
        interval,
        start_frame,
        xfer_flags,
        ndesc,
    )
    return hdr + data


def unpack_usbmon_packet(buf: bytes | memoryview) -> tuple[UsbmonHeader, bytes]:
    """Unpack a 64-byte usbmon_packet header and captured payload slice."""
    if len(buf) < USBMON_HEADER_STRUCT.size:
        raise ValueError(f"Short usbmon buffer: {len(buf)} < 64 bytes")
    fields = USBMON_HEADER_STRUCT.unpack_from(buf, 0)
    hdr = UsbmonHeader(*fields)
    payload_end = min(len(buf), USBMON_HEADER_STRUCT.size + hdr.len_cap)
    payload = bytes(buf[USBMON_HEADER_STRUCT.size : payload_end])
    return hdr, payload


@dataclass(slots=True)
class _PendingUrb:
    submit_ts_us: int
    xfer_type: int
    epnum: int
    flag_setup: int
    setup: bytes
    length: int
    data: bytes


def _bytes_to_hex(data: bytes) -> str:
    return data.hex(" ") if data else ""


def _packet_mem_bytes(pkt: UnifiedPacket) -> int:
    """Approximate in-memory weight of a UnifiedPacket for byte-budget eviction."""
    return len(pkt.raw_hex) + len(pkt.desc) + 256


class UsbmonDecoder:
    """Stateful binary usbmon decoder implementing Bus Hound S+C merge & BOT/UASP tracking."""

    def __init__(
        self,
        *,
        bus: int,
        addr: int,
        protocol: TransportProtocol = "BOT",
        snaplen: int | None = None,
        calibrator: ClockCalibrator | None = None,
        target_lun_num: int | None = None,
    ) -> None:
        self.bus = bus
        self.addr = addr
        self.protocol = protocol
        self.snaplen: int | None = None if snaplen is None else max(0, snaplen)
        self.calibrator = calibrator or ClockCalibrator()
        self.target_lun_num = target_lun_num
        self._dev_id = f"{bus}.{addr}"

        self._pending: dict[tuple[int, int], _PendingUrb] = {}
        # Active BOT transaction tracking (per device)
        self._bot_tag: int | None = None
        self._bot_opcode: int | None = None
        self._bot_lun: int | None = None
        self._recal_counter: int = 0

    def _slice_payload(self, data: bytes) -> bytes:
        if self.snaplen is None:
            return data
        return data[: self.snaplen] if self.snaplen > 0 else b""

    def feed_packet(self, raw_packet: bytes | memoryview) -> list[RawEvent]:
        """Feed one raw 64B header + payload packet; returns 0 or 1 merged RawEvent."""
        hdr, data = unpack_usbmon_packet(raw_packet)
        return self.feed_header_and_data(hdr, data)

    def feed_header_and_data(self, hdr: UsbmonHeader, data: bytes) -> list[RawEvent]:
        if hdr.busnum != self.bus or hdr.devnum != self.addr:
            return []

        self._recal_counter += 1
        if (self._recal_counter & 0x3F) == 0:
            self.calibrator.maybe_recalibrate()
        ts_us = self.calibrator.usbmon_to_mono_us(hdr.ts_sec, hdr.ts_usec)
        ev_char = chr(hdr.ev_type)
        key = (hdr.urb_id, hdr.epnum)

        if ev_char == "S":
            self._pending[key] = _PendingUrb(
                submit_ts_us=ts_us,
                xfer_type=hdr.xfer_type,
                epnum=hdr.epnum,
                flag_setup=hdr.flag_setup,
                setup=hdr.setup,
                length=hdr.length,
                data=data,
            )
            return []

        if ev_char == "E":
            self._pending.pop(key, None)
            err_info = decode_usb_errno(hdr.status)
            return [
                RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=format_endpoint(hdr.epnum),
                    tag=self._bot_tag,
                    phase=Phase.USTS,
                    raw_hex="",
                    full_len=0,
                    desc=f"SUBMIT ERROR: {err_info.summary}",
                    details=dict(err_info.details),
                    is_error=True,
                )
            ]

        if ev_char != "C":
            return []

        pending = self._pending.pop(key, None)
        latency_us = max(0, ts_us - pending.submit_ts_us) if pending is not None else None
        ep_label = format_endpoint(hdr.epnum)
        is_in = bool(hdr.epnum & 0x80)

        # 1. Control transfers (EP0)
        if hdr.xfer_type == _XFER_CTRL:
            return [self._handle_control(ts_us, hdr, data, pending, latency_us, ep_label)]

        # 2. Isochronous transfers
        if hdr.xfer_type == _XFER_ISO:
            shown = self._slice_payload(data)
            details = self._base_details(latency_us)
            return [
                RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=None,
                    phase=Phase.ISOC,
                    raw_hex=_bytes_to_hex(shown),
                    full_len=hdr.length,
                    desc=f"ISOC ({hdr.length}B)",
                    details=details,
                    is_error=hdr.status != 0,
                )
            ]

        # 3. Bulk / Interrupt transfers
        payload = data if is_in else (pending.data if pending is not None else data)
        full_len = hdr.length if is_in else (pending.length if pending is not None else hdr.length)
        details = self._base_details(latency_us)

        # Non-zero USB completion status (excluding normal short-packet EREMOTEIO / EINPROGRESS)
        if hdr.status not in (0, -121, -115):
            err_info = decode_usb_errno(hdr.status)
            details.update(err_info.details)
            return [
                RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=self._bot_tag,
                    phase=Phase.USTS,
                    raw_hex="",
                    full_len=full_len,
                    desc=err_info.summary,
                    details=details,
                    is_error=True,
                )
            ]

        if self.protocol == "UASP":
            ev = self._handle_uasp_bulk(ts_us, is_in, ep_label, payload, full_len, details)
        else:
            ev = self._handle_bot_bulk(ts_us, is_in, ep_label, payload, full_len, details)
        return [ev] if ev is not None else []

    def flush_pending_submits(self) -> list[RawEvent]:
        """Flush uncompleted orphan Submit ('S') URBs on session stop as pending errors."""
        out: list[RawEvent] = []
        for (_, _), pending in sorted(
            self._pending.items(), key=lambda item: item[1].submit_ts_us
        ):
            ep_label = format_endpoint(pending.epnum)
            is_in = bool(pending.epnum & 0x80)
            if pending.xfer_type == _XFER_CTRL and pending.flag_setup == 0:
                setup_info = decode_usb_setup(pending.setup)
                phase = Phase.CTL
                raw_hex = _bytes_to_hex(pending.setup)
                desc = f"[PENDING] {setup_info.summary}"
                details = {"urb_state": "pending", **setup_info.details}
            else:
                phase = Phase.IN if is_in else Phase.OUT
                shown = self._slice_payload(pending.data)
                raw_hex = _bytes_to_hex(shown)
                desc = f"[PENDING] {phase.value} ({pending.length}B, no completion)"
                details = {"urb_state": "pending"}
            out.append(
                RawEvent(
                    ts_us=pending.submit_ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=self._bot_tag,
                    phase=phase,
                    raw_hex=raw_hex,
                    full_len=pending.length,
                    desc=desc,
                    details=details,
                    is_error=True,
                )
            )
        self._pending.clear()
        return out

    @staticmethod
    def _base_details(latency_us: int | None) -> dict[str, str]:
        return {"urb_latency_us": str(latency_us)} if latency_us is not None else {}

    def _handle_control(
        self,
        ts_us: int,
        hdr: UsbmonHeader,
        data: bytes,
        pending: _PendingUrb | None,
        latency_us: int | None,
        ep_label: str,
    ) -> RawEvent:
        details = self._base_details(latency_us)
        setup_bytes = b""
        if pending is not None and pending.flag_setup == 0:
            setup_bytes = pending.setup
        elif hdr.flag_setup == 0:
            setup_bytes = hdr.setup

        if setup_bytes:
            setup_info = decode_usb_setup(setup_bytes)
            details.update(setup_info.details)
            req = setup_info.details.get("request", "")
            is_reset = req in ("BULK_ONLY_MASS_STORAGE_RESET", "SET_FEATURE(PORT_RESET)")
            phase = Phase.RESET if is_reset else Phase.CTL
            desc = setup_info.summary
            is_err = setup_info.is_error
            if hdr.status not in (0, -121, -115):
                err_info = decode_usb_errno(hdr.status)
                details["usb_status"] = err_info.summary
                details["bushound_equiv"] = err_info.details["bushound_equiv"]
                phase = Phase.USTS
                desc = f"{setup_info.summary} -> {err_info.summary}"
                is_err = True
            return RawEvent(
                ts_us=ts_us,
                layer="USB",
                dev=self._dev_id,
                ep=ep_label,
                tag=None,
                phase=phase,
                raw_hex=_bytes_to_hex(setup_bytes),  # 8B Setup NEVER truncated
                full_len=8,
                desc=desc,
                details=details,
                is_error=is_err,
            )

        shown = self._slice_payload(data)
        if hdr.status not in (0, -121, -115):
            err_info = decode_usb_errno(hdr.status)
            details.update(err_info.details)
            return RawEvent(
                ts_us=ts_us,
                layer="USB",
                dev=self._dev_id,
                ep=ep_label,
                tag=None,
                phase=Phase.USTS,
                raw_hex=_bytes_to_hex(shown),
                full_len=hdr.length,
                desc=err_info.summary,
                details=details,
                is_error=True,
            )
        return RawEvent(
            ts_us=ts_us,
            layer="USB",
            dev=self._dev_id,
            ep=ep_label,
            tag=None,
            phase=Phase.CTL,
            raw_hex=_bytes_to_hex(shown),
            full_len=hdr.length,
            desc=f"CTL ({hdr.length}B)",
            details=details,
            is_error=False,
        )

    def _handle_bot_bulk(
        self,
        ts_us: int,
        is_in: bool,
        ep_label: str,
        payload: bytes,
        full_len: int,
        details: dict[str, str],
    ) -> RawEvent | None:
        # Bulk-OUT: check 31-byte CBW ('USBC') -> NEVER truncate
        if not is_in and len(payload) >= 31:
            cbw = decode_cbw(payload)
            if cbw is not None:
                lun_val = int(cbw.details["lun"])
                opcode_hex = cbw.details.get("cdb_opcode")
                opcode_val = int(opcode_hex, 16) if opcode_hex is not None else None
                self._bot_tag = cbw.tag
                self._bot_opcode = opcode_val
                self._bot_lun = lun_val
                if self.target_lun_num is not None and lun_val != self.target_lun_num:
                    return None
                details.update(cbw.details)
                return RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=cbw.tag,
                    phase=Phase.OUT,
                    raw_hex=_bytes_to_hex(payload[:31]),
                    full_len=31,
                    desc=cbw.summary,
                    details=details,
                    is_error=False,
                )

        # Best-effort LUN filter for active BOT transaction
        if (
            self.target_lun_num is not None
            and self._bot_lun is not None
            and self._bot_lun != self.target_lun_num
        ):
            if is_in and len(payload) == 13 and decode_csw(payload) is not None:
                self._bot_tag = None
                self._bot_opcode = None
                self._bot_lun = None
            return None

        # Bulk-IN: check 13-byte CSW ('USBS') -> NEVER truncate
        if is_in and len(payload) == 13:
            csw = decode_csw(payload)
            if csw is not None:
                tag_mismatch = self._bot_tag is not None and csw.tag != self._bot_tag
                details.update(csw.details)
                if tag_mismatch:
                    details["tag_mismatch"] = f"expected {self._bot_tag}, got {csw.tag}"
                is_err = csw.is_error or tag_mismatch
                phase = Phase.SPSTS if is_err else Phase.IN
                desc = f"{csw.summary} (TAG MISMATCH)" if tag_mismatch else csw.summary
                self._bot_tag = None
                self._bot_opcode = None
                self._bot_lun = None
                return RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=csw.tag,
                    phase=phase,
                    raw_hex=_bytes_to_hex(payload),
                    full_len=13,
                    desc=desc,
                    details=details,
                    is_error=is_err,
                )

        # Bulk-IN following BOT REQUEST SENSE (0x03) -> NEVER truncate Sense payload!
        if is_in and self._bot_opcode == 0x03 and payload:
            preserved = payload[:252]
            sense_info = decode_sense(preserved)
            details["source"] = "usb_bot_request_sense"
            details.update(sense_info.details)
            return RawEvent(
                ts_us=ts_us,
                layer="USB",
                dev=self._dev_id,
                ep=ep_label,
                tag=self._bot_tag,
                phase=Phase.SENSE,
                raw_hex=_bytes_to_hex(preserved),
                full_len=full_len,
                desc=sense_info.summary,
                details=details,
                is_error=sense_info.is_error,
            )

        # Regular Bulk Data Stage -> apply snaplen truncation ONLY here
        shown = self._slice_payload(payload)
        phase = Phase.IN if is_in else Phase.OUT
        return RawEvent(
            ts_us=ts_us,
            layer="USB",
            dev=self._dev_id,
            ep=ep_label,
            tag=self._bot_tag,
            phase=phase,
            raw_hex=_bytes_to_hex(shown),
            full_len=full_len,
            desc=f"{phase.value} ({full_len}B)",
            details=details,
            is_error=False,
        )

    def _handle_uasp_bulk(
        self,
        ts_us: int,
        is_in: bool,
        ep_label: str,
        payload: bytes,
        full_len: int,
        details: dict[str, str],
    ) -> RawEvent:
        iu = decode_uasp_iu(payload) if payload else None
        if iu is not None:
            iu_id = payload[0]
            details.update(iu.details)
            if iu_id == 0x01:  # Command IU (OUT) -> never truncate
                return RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=iu.tag,
                    phase=Phase.OUT,
                    raw_hex=_bytes_to_hex(payload),
                    full_len=full_len,
                    desc=iu.summary,
                    details=details,
                    is_error=False,
                )
            if iu_id == 0x03:  # Sense IU (IN) -> never truncate
                sense_len = int(iu.details.get("sense_len", "0"))
                if iu.is_error:
                    phase = Phase.SENSE if sense_len > 0 else Phase.SCSI
                else:
                    phase = Phase.IN
                return RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=iu.tag,
                    phase=phase,
                    raw_hex=_bytes_to_hex(payload),
                    full_len=full_len,
                    desc=iu.summary,
                    details=details,
                    is_error=iu.is_error,
                )
            if iu_id == 0x04:  # Response IU (IN) -> never truncate
                phase = Phase.SPSTS if iu.is_error else Phase.IN
                return RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=iu.tag,
                    phase=phase,
                    raw_hex=_bytes_to_hex(payload),
                    full_len=full_len,
                    desc=iu.summary,
                    details=details,
                    is_error=iu.is_error,
                )
            if iu_id == 0x05:  # Task Management IU (OUT) -> never truncate
                func = payload[4] if len(payload) >= 5 else 0
                phase = Phase.RESET if func in (0x08, 0x10) else Phase.OUT
                return RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=iu.tag,
                    phase=phase,
                    raw_hex=_bytes_to_hex(payload),
                    full_len=full_len,
                    desc=iu.summary,
                    details=details,
                    is_error=iu.is_error,
                )
            if iu_id in (0x06, 0x07):  # Read Ready / Write Ready IU
                return RawEvent(
                    ts_us=ts_us,
                    layer="USB",
                    dev=self._dev_id,
                    ep=ep_label,
                    tag=iu.tag,
                    phase=Phase.IN,
                    raw_hex=_bytes_to_hex(payload),
                    full_len=full_len,
                    desc=iu.summary,
                    details=details,
                    is_error=False,
                )

        # UASP Bulk Data-In / Data-Out -> apply snaplen
        shown = self._slice_payload(payload)
        phase = Phase.IN if is_in else Phase.OUT
        return RawEvent(
            ts_us=ts_us,
            layer="USB",
            dev=self._dev_id,
            ep=ep_label,
            tag=None,
            phase=phase,
            raw_hex=_bytes_to_hex(shown),
            full_len=full_len,
            desc=f"{phase.value} ({full_len}B)",
            details=details,
            is_error=False,
        )


class UsbmonKernelReader:
    """Reads binary events from /dev/usbmon<N> via mmap+MON_IOCX_MFETCH or MON_IOCX_GETX."""

    def __init__(
        self,
        *,
        bus: int,
        decoder: UsbmonDecoder,
        ring_size_bytes: int | None = None,
        fetch_cap_bytes: int | None = None,
    ) -> None:
        self.bus = bus
        self.decoder = decoder
        if ring_size_bytes is None:
            ring_size_bytes = (
                8 * 1024 * 1024 if decoder.snaplen is None else 2 * 1024 * 1024
            )
        self.ring_size_bytes = ring_size_bytes
        if fetch_cap_bytes is None:
            self.fetch_cap_bytes = (
                ring_size_bytes // 4
                if decoder.snaplen is None
                else max(512, decoder.snaplen, 256)
            )
        else:
            self.fetch_cap_bytes = (
                fetch_cap_bytes
                if decoder.snaplen is None
                else max(fetch_cap_bytes, decoder.snaplen, 256)
            )
        self._fd: int | None = None
        self._mm: mmap.mmap | None = None
        self._ring_size = 0
        self._cached_dropped: int = 0

    @property
    def cached_dropped(self) -> int:
        """Lock-free cached kernel dropped count refreshed on the usbmon worker thread."""
        return self._cached_dropped

    def open(self) -> None:
        dev_path = f"/dev/usbmon{self.bus}"
        try:
            # Always use O_NONBLOCK so MON_IOCX_MFETCH / GETX never block inside the kernel
            # when an in-flight USB ioctl/URB has not completed yet.
            self._fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"USB capture device '{dev_path}' not found. "
                "Initialize usbmon and permissions with: sudo \"$(command -v uscap)\" setup"
            ) from exc
        except PermissionError as exc:
            raise RuntimeError(
                f"Permission denied opening '{dev_path}'. "
                "Run 'sudo \"$(command -v uscap)\" setup' and re-login (or newgrp uscap), "
                "or run with sudo for a one-off capture."
            ) from exc

        try:
            fcntl.ioctl(self._fd, MON_IOCT_RING_SIZE, self.ring_size_bytes)
        except OSError:
            if self.ring_size_bytes > 2 * 1024 * 1024:
                try:
                    fcntl.ioctl(self._fd, MON_IOCT_RING_SIZE, 2 * 1024 * 1024)
                except OSError:
                    pass

        try:
            actual_size = fcntl.ioctl(self._fd, MON_IOCQ_RING_SIZE, 0)
            if actual_size > 0:
                self._mm = mmap.mmap(self._fd, actual_size, prot=mmap.PROT_READ)
                self._ring_size = actual_size
        except OSError:
            self._mm = None
            self._ring_size = 0

    def read_dropped(self) -> int:
        if self._fd is None:
            return self._cached_dropped
        stats = _MonBinStats()
        try:
            fcntl.ioctl(self._fd, MON_IOCG_STATS, stats, True)
            self._cached_dropped = int(stats.dropped)
            return self._cached_dropped
        except OSError:
            return self._cached_dropped

    def run_loop(
        self,
        stop_event: threading.Event,
        on_event: Callable[[RawEvent], None],
    ) -> None:
        if self._fd is None:
            return
        if self._mm is not None:
            self._run_mfetch_loop(stop_event, on_event)
        else:
            self._run_getx_loop(stop_event, on_event)

    def _run_mfetch_loop(
        self,
        stop_event: threading.Event,
        on_event: Callable[[RawEvent], None],
    ) -> None:
        assert self._fd is not None and self._mm is not None
        vec_len = 256
        offvec = (ctypes.c_uint32 * vec_len)()
        nflush = 0
        hdr_size = USBMON_HEADER_STRUCT.size
        unpack_from = USBMON_HEADER_STRUCT.unpack_from
        target_bus = self.decoder.bus
        target_addr = self.decoder.addr
        mm = self._mm
        ring_size = self._ring_size
        fetch_cap = self.fetch_cap_bytes
        feed = self.decoder.feed_header_and_data
        last_stats_ts = time.monotonic()
        while not stop_event.is_set():
            ready, _, _ = select.select([self._fd], [], [], 0.05)
            now = time.monotonic()
            if now - last_stats_ts >= 0.5:
                self.read_dropped()
                last_stats_ts = now
            if not ready:
                if nflush > 0:
                    # Flush previously consumed slots so the kernel ring stays clear while idle
                    flush_req = _MonBinMfetch(offvec=offvec, nfetch=0, nflush=nflush)
                    try:
                        fcntl.ioctl(self._fd, MON_IOCX_MFETCH, flush_req, True)
                        nflush = 0
                    except OSError as exc:
                        if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                            break
                continue
            mfetch = _MonBinMfetch(offvec=offvec, nfetch=vec_len, nflush=nflush)
            try:
                fcntl.ioctl(self._fd, MON_IOCX_MFETCH, mfetch, True)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    continue
                break
            count = int(mfetch.nfetch)
            nflush = count
            for idx in range(count):
                off = int(offvec[idx])
                if off + hdr_size > ring_size:
                    continue
                fields = unpack_from(mm, off)
                # Filter non-target bus/device BEFORE copying payload out of mmap
                if fields[5] != target_bus or fields[4] != target_addr:
                    continue
                hdr = UsbmonHeader(*fields)
                if hdr.len_cap > 0:
                    data_start = off + hdr_size
                    cap_len = min(hdr.len_cap, fetch_cap)
                    data_end = min(ring_size, data_start + cap_len)
                    payload = mm[data_start:data_end]
                else:
                    payload = b""
                for ev in feed(hdr, payload):
                    on_event(ev)

    def _run_getx_loop(
        self,
        stop_event: threading.Event,
        on_event: Callable[[RawEvent], None],
    ) -> None:
        assert self._fd is not None
        getx_alloc = min(self.fetch_cap_bytes, 256 * 1024)
        hdr_buf = (ctypes.c_ubyte * USBMON_HEADER_STRUCT.size)()
        data_buf = (ctypes.c_ubyte * getx_alloc)()
        last_stats_ts = time.monotonic()
        while not stop_event.is_set():
            ready, _, _ = select.select([self._fd], [], [], 0.05)
            now = time.monotonic()
            if now - last_stats_ts >= 0.5:
                self.read_dropped()
                last_stats_ts = now
            if not ready:
                continue
            req = _MonBinGet(
                hdr=ctypes.addressof(hdr_buf),
                data=ctypes.addressof(data_buf),
                alloc=getx_alloc,
            )
            try:
                fcntl.ioctl(self._fd, MON_IOCX_GETX, req, True)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    continue
                break
            fields = USBMON_HEADER_STRUCT.unpack_from(bytes(hdr_buf), 0)
            hdr = UsbmonHeader(*fields)
            payload = bytes(data_buf[: min(hdr.len_cap, getx_alloc)])
            for ev in self.decoder.feed_header_and_data(hdr, payload):
                on_event(ev)

    def close(self) -> None:
        if self._mm is not None:
            try:
                self._mm.close()
            except OSError:
                pass
            self._mm = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


# ---------------------------------------------------------------------------
# Linux ftrace SCSI tracepoint parser & isolated tracefs reader
# ---------------------------------------------------------------------------
_TRACE_LINE_RE = re.compile(
    r"^\s*.+?\s+\[\d+\]\s+\S+\s+(\d+)\.(\d+):\s+(scsi_[a-z_]+):\s+(.*)$"
)
_HOST_FIELDS_RE = re.compile(r"host_no=(\d+)(?:\s+channel=(\d+)\s+id=(\d+)\s+lun=(\d+))?")
_DRIVER_TAG_RE = re.compile(r"driver_tag=(-?\d+)")
_RAW_CDB_RE = re.compile(r"raw=([0-9a-fA-F ]+)\)")
_RESULT_RE = re.compile(r"result=\(driver=(\S+)\s+host=(\S+)\s+message=(\S+)\s+status=(\S+)\)")
_SENSE_TUPLE_RE = re.compile(
    r"sense=\(key=(0x[0-9a-fA-F]+|\d+)\s+asc=(0x[0-9a-fA-F]+|\d+)\s+ascq=(0x[0-9a-fA-F]+|\d+)\)"
)
_RTN_RE = re.compile(r"rtn=(\S+)")

_SAM_STATUS_HEX: dict[str, tuple[str, str]] = {
    "SAM_STAT_GOOD": ("00", "GOOD"),
    "SAM_STAT_CHECK_CONDITION": ("02", "CHECK CONDITION"),
    "SAM_STAT_CONDITION_MET": ("04", "CONDITION MET"),
    "SAM_STAT_BUSY": ("08", "BUSY"),
    "SAM_STAT_RESERVATION_CONFLICT": ("18", "RESERVATION CONFLICT"),
    "SAM_STAT_COMMAND_TERMINATED": ("22", "COMMAND TERMINATED"),
    "SAM_STAT_TASK_SET_FULL": ("28", "TASK SET FULL"),
    "SAM_STAT_ACA_ACTIVE": ("30", "ACA ACTIVE"),
    "SAM_STAT_TASK_ABORTED": ("40", "TASK ABORTED"),
}


class CaptureError(RuntimeError):
    """Raised when kernel tracing setup, permissions, or locking prevents capture."""


class FtraceScsiParser:
    """Parses Linux 7.0+ events/scsi/* trace_pipe lines into RawEvent records."""

    def __init__(
        self,
        *,
        target_host: int | None,
        target_lun: str | None = None,
    ) -> None:
        self.target_host = target_host
        self.target_lun = target_lun

    def parse_line(self, line: str) -> list[RawEvent]:
        if "scsi_" not in line:
            return []
        m = _TRACE_LINE_RE.match(line.strip())
        if not m:
            return []

        ts_us = int(m.group(1)) * 1_000_000 + int(m.group(2).ljust(6, "0")[:6])
        event_name = m.group(3)
        body = m.group(4)

        hm = _HOST_FIELDS_RE.search(body)
        if not hm:
            return []

        host_no = int(hm.group(1))
        if self.target_host is not None and host_no != self.target_host:
            return []

        if hm.group(2) is not None:
            dev_id = f"{host_no}:{hm.group(2)}:{hm.group(3)}:{hm.group(4)}"
            if self.target_lun is not None and dev_id != self.target_lun:
                return []
        else:
            dev_id = f"host{host_no}"

        tag_match = _DRIVER_TAG_RE.search(body)
        tag = int(tag_match.group(1)) if tag_match and int(tag_match.group(1)) >= 0 else None

        if event_name == "scsi_eh_wakeup":
            return [
                RawEvent(
                    ts_us=ts_us,
                    layer="SCSI",
                    dev=dev_id,
                    tag=None,
                    phase=Phase.RESET,
                    raw_hex="",
                    full_len=0,
                    desc=f"SCSI EH WAKEUP (host{host_no})",
                    details={"event": event_name, "host_no": str(host_no)},
                    is_error=True,
                )
            ]

        raw_match = _RAW_CDB_RE.search(body)
        raw_cdb_hex = raw_match.group(1).strip().lower() if raw_match else ""
        if raw_cdb_hex:
            try:
                cdb_bytes = bytes.fromhex(raw_cdb_hex)
            except ValueError:
                cdb_bytes = parse_hex_bytes(raw_cdb_hex)
        else:
            cdb_bytes = b""

        if event_name == "scsi_dispatch_cmd_start":
            cdb_info = decode_cdb(cdb_bytes)
            details = {"event": event_name, **cdb_info.details}
            return [
                RawEvent(
                    ts_us=ts_us,
                    layer="SCSI",
                    dev=dev_id,
                    tag=tag,
                    phase=Phase.CDB,
                    raw_hex=raw_cdb_hex,
                    full_len=len(cdb_bytes),
                    desc=cdb_info.summary,
                    details=details,
                    is_error=False,
                )
            ]

        if event_name == "scsi_dispatch_cmd_error":
            rtn_match = _RTN_RE.search(body)
            rtn = rtn_match.group(1) if rtn_match else "UNKNOWN"
            return [
                RawEvent(
                    ts_us=ts_us,
                    layer="SCSI",
                    dev=dev_id,
                    tag=tag,
                    phase=Phase.SSTS,
                    raw_hex=raw_cdb_hex,
                    full_len=len(cdb_bytes),
                    desc=f"DISPATCH ERROR ({rtn})",
                    details={"event": event_name, "rtn": rtn},
                    is_error=True,
                )
            ]

        if event_name in ("scsi_dispatch_cmd_done", "scsi_dispatch_cmd_timeout"):
            out: list[RawEvent] = []
            res_match = _RESULT_RE.search(body)
            host_byte = res_match.group(2) if res_match else "DID_OK"
            status_sym = res_match.group(4) if res_match else "SAM_STAT_GOOD"
            status_hex, status_label = _SAM_STATUS_HEX.get(status_sym, ("ff", status_sym))

            if event_name == "scsi_dispatch_cmd_timeout":
                out.append(
                    RawEvent(
                        ts_us=ts_us,
                        layer="SCSI",
                        dev=dev_id,
                        tag=tag,
                        phase=Phase.SSTS,
                        raw_hex=raw_cdb_hex,
                        full_len=len(cdb_bytes),
                        desc=f"SCSI TIMEOUT ({host_byte})",
                        details={
                            "event": event_name,
                            "host": host_byte,
                            "status": status_sym,
                        },
                        is_error=True,
                    )
                )
            elif host_byte != "DID_OK":
                phase = Phase.RESET if host_byte == "DID_RESET" else Phase.SSTS
                out.append(
                    RawEvent(
                        ts_us=ts_us,
                        layer="SCSI",
                        dev=dev_id,
                        tag=tag,
                        phase=phase,
                        raw_hex=status_hex,
                        full_len=1,
                        desc=f"{host_byte} ({status_label})",
                        details={"event": event_name, "host": host_byte, "status": status_sym},
                        is_error=True,
                    )
                )
            elif status_sym == "SAM_STAT_GOOD":
                out.append(
                    RawEvent(
                        ts_us=ts_us,
                        layer="SCSI",
                        dev=dev_id,
                        tag=tag,
                        phase=Phase.OK,
                        raw_hex="00",
                        full_len=1,
                        desc="GOOD",
                        details={"event": event_name, "host": host_byte, "status": status_sym},
                        is_error=False,
                    )
                )
            else:
                out.append(
                    RawEvent(
                        ts_us=ts_us,
                        layer="SCSI",
                        dev=dev_id,
                        tag=tag,
                        phase=Phase.SCSI,
                        raw_hex=status_hex,
                        full_len=1,
                        desc=status_label,
                        details={"event": event_name, "host": host_byte, "status": status_sym},
                        is_error=True,
                    )
                )

            sm = _SENSE_TUPLE_RE.search(body)
            if sm:
                sk = int(sm.group(1), 0)
                asc = int(sm.group(2), 0)
                ascq = int(sm.group(3), 0)
                if sk != 0:
                    sense_info = decode_sense_tuple(sk, asc, ascq, source="ftrace")
                    out.append(
                        RawEvent(
                            ts_us=ts_us,
                            layer="SCSI",
                            dev=dev_id,
                            tag=tag,
                            phase=Phase.SENSE,
                            raw_hex=f"{sk:02x} {asc:02x} {ascq:02x}",
                            full_len=3,
                            desc=sense_info.summary,
                            details=dict(sense_info.details),
                            is_error=True,
                        )
                    )
            return out

        return []


def resolve_trace_instance_dir(trace_dir: Path | None = None) -> Path:
    if trace_dir is not None:
        return trace_dir
    primary = Path("/sys/kernel/tracing/instances/uscap")
    if primary.exists():
        return primary
    fallback = Path("/sys/kernel/debug/tracing/instances/uscap")
    if fallback.exists():
        return fallback
    return primary


class FtraceScsiReader:
    """Reads isolated /sys/kernel/tracing/instances/uscap/trace_pipe with clean lifecycle."""

    def __init__(
        self,
        *,
        parser: FtraceScsiParser,
        trace_dir: Path | None = None,
    ) -> None:
        self.parser = parser
        self.trace_dir = resolve_trace_instance_dir(trace_dir)
        self._pipe_fd: int | None = None
        self._tracing_enabled = False

    def open(self) -> None:
        pipe_path = self.trace_dir / "trace_pipe"
        trace_path = self.trace_dir / "trace"
        on_path = self.trace_dir / "tracing_on"

        if not self.trace_dir.is_dir() or not pipe_path.exists():
            raise CaptureError(
                f"Isolated tracefs instance '{self.trace_dir}' not found. "
                "Initialize it with: sudo \"$(command -v uscap)\" setup "
                "(or run capture with sudo for automatic one-off setup)."
            )

        try:
            # Clear stale historical trace events and enable tracing
            with open(trace_path, "w", encoding="utf-8"):
                pass
            with open(on_path, "w", encoding="utf-8") as fh:
                fh.write("1\n")
            self._tracing_enabled = True
            self._pipe_fd = os.open(pipe_path, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError as exc:
            self._disable_tracing()
            raise CaptureError(
                f"Permission denied accessing '{self.trace_dir}'. "
                "Run 'sudo \"$(command -v uscap)\" setup' and re-login (or newgrp uscap), "
                "or run with sudo for a one-off capture."
            ) from exc
        except OSError as exc:
            self._disable_tracing()
            raise CaptureError(f"Failed to open ftrace instance '{self.trace_dir}': {exc}") from exc

    def _disable_tracing(self) -> None:
        if not self._tracing_enabled:
            return
        try:
            with open(self.trace_dir / "tracing_on", "w", encoding="utf-8") as fh:
                fh.write("0\n")
        except OSError:
            pass
        self._tracing_enabled = False

    def run_loop(
        self,
        stop_event: threading.Event,
        on_event: Callable[[RawEvent], None],
    ) -> None:
        if self._pipe_fd is None:
            return
        buf = ""
        while not stop_event.is_set():
            # On Linux 6.2+/7.0, tracefs defaults buffer_percent=50 so select() may not
            # wake immediately for small bursts. Poll with a short timeout and still try
            # a non-blocking read() so SCSI events drain within <= 10 ms.
            select.select([self._pipe_fd], [], [], 0.01)
            try:
                chunk = os.read(self._pipe_fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                time.sleep(0.01)
                continue
            lines = (buf + chunk.decode("utf-8", errors="replace")).split("\n")
            buf = lines.pop()
            parse_line = self.parser.parse_line
            for line in lines:
                for ev in parse_line(line):
                    on_event(ev)

    def close(self) -> None:
        self._disable_tracing()
        if self._pipe_fd is not None:
            try:
                os.close(self._pipe_fd)
            except OSError:
                pass
            self._pipe_fd = None


# ---------------------------------------------------------------------------
# Lightweight stdlib AF_NETLINK PNP listener (zero extra dependencies)
# ---------------------------------------------------------------------------
def parse_uevent_message(
    raw_msg: bytes,
    *,
    target_port_path: str,
    target_dev_id: str,
    ts_us: int,
    target_scsi_host: int | None = None,
) -> tuple[RawEvent | None, bool]:
    """Parse a Linux NETLINK_KOBJECT_UEVENT message for target device PNP events."""
    parts = raw_msg.decode("utf-8", errors="replace").split("\x00")
    kv: dict[str, str] = {}
    for part in parts[1:]:
        if "=" in part:
            k, v = part.split("=", 1)
            kv[k] = v

    action = kv.get("ACTION", "")
    subsystem = kv.get("SUBSYSTEM", "")
    devpath = kv.get("DEVPATH", "")
    devtype = kv.get("DEVTYPE", "")

    if action not in ("add", "remove", "bind", "unbind"):
        return None, False
    if subsystem not in ("usb", "scsi", "block"):
        return None, False

    port_token = f"/{target_port_path}"
    matches_port = (
        devpath.endswith(port_token)
        or f"{port_token}/" in devpath
        or f"{port_token}:" in devpath
    )
    matches_host = target_scsi_host is not None and f"/host{target_scsi_host}/" in devpath
    if not (matches_port or matches_host):
        return None, False

    is_target_remove = (
        action == "remove"
        and subsystem == "usb"
        and (devpath.endswith(port_token) or devtype == "usb_device")
    )
    desc = f"PNP {action} ({subsystem} {target_port_path})"
    ev = RawEvent(
        ts_us=ts_us,
        layer="SYS",
        dev=target_dev_id,
        tag=None,
        phase=Phase.PNP,
        raw_hex="",
        full_len=0,
        desc=desc,
        details={
            "action": action,
            "subsystem": subsystem,
            "devtype": devtype,
            "devpath": devpath,
        },
        is_error=action in ("remove", "unbind"),
    )
    return ev, is_target_remove


class NetlinkPnpReader:
    """Stdlib AF_NETLINK uevent listener for target USB/SCSI/block PNP transitions."""

    def __init__(
        self,
        *,
        target_port_path: str,
        target_dev_id: str,
        target_scsi_host: int | None,
        calibrator: ClockCalibrator,
    ) -> None:
        self.target_port_path = target_port_path
        self.target_dev_id = target_dev_id
        self.target_scsi_host = target_scsi_host
        self.calibrator = calibrator
        self._sock: socket.socket | None = None

    def open(self) -> None:
        netlink_kobject_uevent = getattr(socket, "NETLINK_KOBJECT_UEVENT", 15)
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, netlink_kobject_uevent)
        sock.bind((os.getpid(), 1))
        sock.settimeout(0.05)
        self._sock = sock

    def run_loop(
        self,
        stop_event: threading.Event,
        on_event: Callable[[RawEvent], None],
        on_remove: Callable[[], None] | None = None,
    ) -> None:
        if self._sock is None:
            return
        while not stop_event.is_set():
            try:
                data = self._sock.recv(8192)
            except TimeoutError:
                continue
            except OSError:
                break
            ev, is_target_remove = parse_uevent_message(
                data,
                target_port_path=self.target_port_path,
                target_dev_id=self.target_dev_id,
                ts_us=self.calibrator.now_mono_us(),
                target_scsi_host=self.target_scsi_host,
            )
            if ev is not None:
                on_event(ev)
            if is_target_remove and on_remove is not None:
                on_remove()
                break

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


# ---------------------------------------------------------------------------
# CaptureConfig, CaptureStats, and unified CaptureSession
# ---------------------------------------------------------------------------
class _UsbWorkerProto(Protocol):
    def open(self) -> None: ...
    def read_dropped(self) -> int: ...
    def run_loop(
        self, stop_event: threading.Event, on_event: Callable[[RawEvent], None]
    ) -> None: ...
    def close(self) -> None: ...


class _ScsiWorkerProto(Protocol):
    def open(self) -> None: ...
    def run_loop(
        self, stop_event: threading.Event, on_event: Callable[[RawEvent], None]
    ) -> None: ...
    def close(self) -> None: ...


class _PnpWorkerProto(Protocol):
    def open(self) -> None: ...
    def run_loop(
        self,
        stop_event: threading.Event,
        on_event: Callable[[RawEvent], None],
        on_remove: Callable[[], None] | None = None,
    ) -> None: ...
    def close(self) -> None: ...


@dataclass(slots=True)
class CaptureConfig:
    """Configuration for a strict dual-layer, single-device CaptureSession."""

    dev: str
    phases: set[Phase] | None = None
    snaplen: int | None = None
    max_buffer: int = 50_000
    max_buffer_bytes: int = 128 * 1024 * 1024
    reorder_window_ms: float = 25.0
    jsonl_path: Path | None = None
    enable_pnp: bool = True
    trace_dir: Path | None = None
    lock_path: Path = Path("/tmp/uscap_ftrace.lock")


@dataclass(slots=True)
class CaptureStats:
    """Compact summary statistics for CLI, TUI, and MCP consumers."""

    total_packets: int = 0
    error_count: int = 0
    dropped_packets: int = 0
    duration_ms: float = 0.0
    phase_counts: dict[str, int] = field(default_factory=dict)
    error_preview: list[dict[str, Any]] = field(default_factory=list)
    stopped_by_pnp_remove: bool = False


def open_secure_file(path: Path) -> IO[str]:
    """Create/truncate a file strictly with 0600 (owner-only) permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(path, 0o600)
    return os.fdopen(fd, "w", buffering=65536, encoding="utf-8")


class CaptureSession:
    """Coordinates usbmon + isolated tracefs + AF_NETLINK PNP onto one monotonic stream."""

    def __init__(
        self,
        config: CaptureConfig,
        *,
        device_scanner: Callable[[], list[StorageDevice]] = scan_storage_devices,
        usb_worker: _UsbWorkerProto | None = None,
        scsi_worker: _ScsiWorkerProto | None = None,
        pnp_worker: _PnpWorkerProto | None = None,
        root_bootstrap: Callable[[Path | None], bool] | None = None,
    ) -> None:
        self.config = config
        self._scanner = device_scanner
        self._custom_usb = usb_worker
        self._custom_scsi = scsi_worker
        self._custom_pnp = pnp_worker
        self._root_bootstrap = (
            root_bootstrap
            if root_bootstrap is not None
            else (
                ensure_root_runtime_ready
                if (usb_worker is None and scsi_worker is None)
                else None
            )
        )

        self.target_device: StorageDevice | None = None
        self.target_lun: str | None = None

        self._calibrator = ClockCalibrator()
        self._merger = MonotonicMerger(reorder_window_ms=config.reorder_window_ms)
        self._buffer: deque[UnifiedPacket] = deque(maxlen=config.max_buffer)
        self._buffer_bytes: int = 0
        self._subscribers: list[Callable[[UnifiedPacket], None]] = []
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

        self._flock_fh: IO[str] | None = None
        self._jsonl_fh: IO[str] | None = None
        self._jsonl_dirty: bool = False
        self._last_jsonl_flush_ns: int = 0
        self._jsonl_fmt = JsonlFormatter()

        self._usb_worker: _UsbWorkerProto | None = None
        self._scsi_worker: _ScsiWorkerProto | None = None
        self._pnp_worker: _PnpWorkerProto | None = None
        self._usb_decoder: UsbmonDecoder | None = None

        self._trace_dir_active: Path | None = None
        self._started_mono_ns: int = 0
        self._stopped_mono_ns: int = 0
        self._running = False
        self._total_packets = 0
        self._error_count = 0
        self._phase_counts: Counter[str] = Counter()
        self._error_preview: list[dict[str, Any]] = []
        self._stopped_by_pnp_remove = False

    def subscribe(self, callback: Callable[[UnifiedPacket], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def is_running(self) -> bool:
        return self._running and not self._stop_event.is_set()

    def start(self) -> None:
        if self._running:
            raise CaptureError("CaptureSession is already running.")

        # 1. Resolve target device (mandatory --dev)
        try:
            resolved = resolve_device_selector(self.config.dev, self._scanner())
        except DeviceResolutionError as exc:
            raise CaptureError(str(exc)) from exc

        self.target_device = resolved.device
        self.target_lun = resolved.target_lun

        # 2. Acquire single-active-capture flock (prevents multi-process trace_pipe stealing)
        self._acquire_flock()

        try:
            # 2.5. Zero-setup convenience: when running directly as root, auto-bootstrap
            # usbmon + isolated tracefs instance if not yet initialized.
            if self._root_bootstrap is not None:
                try:
                    self._root_bootstrap(self.config.trace_dir)
                except SetupError as exc:
                    raise CaptureError(str(exc)) from exc

            # 3. Prepare workers (strict dual-layer: BOTH usbmon and ftrace required)
            target_lun_num = (
                int(self.target_lun.split(":")[-1]) if self.target_lun is not None else None
            )
            if self._custom_usb is not None:
                self._usb_worker = self._custom_usb
            else:
                self._usb_decoder = UsbmonDecoder(
                    bus=self.target_device.bus,
                    addr=self.target_device.addr,
                    protocol=self.target_device.protocol,
                    snaplen=self.config.snaplen,
                    calibrator=self._calibrator,
                    target_lun_num=target_lun_num,
                )
                self._usb_worker = UsbmonKernelReader(
                    bus=self.target_device.bus,
                    decoder=self._usb_decoder,
                )

            if self._custom_scsi is not None:
                self._scsi_worker = self._custom_scsi
                # Still apply isolated trace buffer clear/tracing_on lifecycle if trace_dir exists
                if self.config.trace_dir is not None and self.config.trace_dir.is_dir():
                    self._toggle_trace_dir(self.config.trace_dir, enable=True)
            else:
                ftrace_parser = FtraceScsiParser(
                    target_host=self.target_device.scsi_host,
                    target_lun=self.target_lun,
                )
                self._scsi_worker = FtraceScsiReader(
                    parser=ftrace_parser,
                    trace_dir=self.config.trace_dir,
                )

            if self.config.enable_pnp:
                if self._custom_pnp is not None:
                    self._pnp_worker = self._custom_pnp
                else:
                    self._pnp_worker = NetlinkPnpReader(
                        target_port_path=self.target_device.port_path,
                        target_dev_id=self.target_device.dev_id,
                        target_scsi_host=self.target_device.scsi_host,
                        calibrator=self._calibrator,
                    )

            # Open BOTH kernel layers strictly (fail-fast)
            self._usb_worker.open()
            self._scsi_worker.open()
            if self._pnp_worker is not None:
                self._pnp_worker.open()

            # Open 0600 JSONL spillover file if requested
            if self.config.jsonl_path is not None:
                self._jsonl_fh = open_secure_file(self.config.jsonl_path)

        except Exception as exc:
            self._cleanup_resources()
            if isinstance(exc, CaptureError):
                raise
            raise CaptureError(str(exc)) from exc

        self._stop_event.clear()
        self._started_mono_ns = time.monotonic_ns()
        self._running = True

        # Start worker threads + periodic merger drainer
        self._threads = [
            threading.Thread(
                target=self._usb_worker.run_loop,
                args=(self._stop_event, self._on_raw_event),
                name="uscap-usb",
                daemon=True,
            ),
            threading.Thread(
                target=self._scsi_worker.run_loop,
                args=(self._stop_event, self._on_raw_event),
                name="uscap-scsi",
                daemon=True,
            ),
            threading.Thread(
                target=self._drain_loop,
                name="uscap-merger",
                daemon=True,
            ),
        ]
        if self._pnp_worker is not None:
            self._threads.append(
                threading.Thread(
                    target=self._pnp_worker.run_loop,
                    args=(self._stop_event, self._on_raw_event, self._on_pnp_remove),
                    name="uscap-pnp",
                    daemon=True,
                )
            )
        for t in self._threads:
            t.start()

    def stop(self) -> CaptureStats:
        if not self._running and self._stopped_mono_ns > 0:
            return self.stats()

        self._stop_event.set()
        for t in self._threads:
            t.join(timeout=1.5)
        self._threads.clear()

        # Flush any uncompleted orphan USB submits ('S') before final merger flush
        if self._usb_decoder is not None:
            for orphan in self._usb_decoder.flush_pending_submits():
                self._on_raw_event(orphan)

        with self._lock:
            flushed = self._merger.flush_all()
        for pkt in flushed:
            self._dispatch_packet(pkt)

        dropped = self._usb_worker.read_dropped() if self._usb_worker is not None else 0
        self._stopped_mono_ns = time.monotonic_ns()
        self._running = False
        self._cleanup_resources()
        return self._build_stats(dropped_override=dropped)

    def wait_until_stopped(self, timeout: float | None = None) -> bool:
        return self._stop_event.wait(timeout=timeout)

    def snapshot(self) -> list[UnifiedPacket]:
        with self._lock:
            return list(self._buffer)

    @property
    def dropped_packets(self) -> int:
        """Lock-free, ioctl-free snapshot of kernel dropped packets for live UI polling."""
        if self._usb_worker is None:
            return 0
        cached = getattr(self._usb_worker, "cached_dropped", None)
        if cached is not None:
            return int(cached)
        return 0

    def stats(self) -> CaptureStats:
        dropped = self._usb_worker.read_dropped() if self._usb_worker is not None else 0
        return self._build_stats(dropped_override=dropped)

    def _build_stats(self, *, dropped_override: int) -> CaptureStats:
        end_ns = self._stopped_mono_ns if self._stopped_mono_ns else time.monotonic_ns()
        dur_ms = (
            round((end_ns - self._started_mono_ns) / 1_000_000.0, 3)
            if self._started_mono_ns
            else 0.0
        )
        with self._lock:
            return CaptureStats(
                total_packets=self._total_packets,
                error_count=self._error_count,
                dropped_packets=dropped_override,
                duration_ms=dur_ms,
                phase_counts=dict(self._phase_counts),
                error_preview=list(self._error_preview),
                stopped_by_pnp_remove=self._stopped_by_pnp_remove,
            )

    def _acquire_flock(self) -> None:
        self.config.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.config.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            fh.close()
            raise CaptureError(
                f"Another uscap capture session is already running (lock held: "
                f"{self.config.lock_path}). Stop the active session first."
            ) from exc
        self._flock_fh = fh

    def _toggle_trace_dir(self, trace_dir: Path, *, enable: bool) -> None:
        if enable:
            with open(trace_dir / "trace", "w", encoding="utf-8"):
                pass
            with open(trace_dir / "tracing_on", "w", encoding="utf-8") as fh:
                fh.write("1\n")
            self._trace_dir_active = trace_dir
        elif self._trace_dir_active is not None:
            try:
                with open(self._trace_dir_active / "tracing_on", "w", encoding="utf-8") as fh:
                    fh.write("0\n")
            except OSError:
                pass
            self._trace_dir_active = None

    def _on_raw_event(self, event: RawEvent) -> None:
        with self._lock:
            emitted = self._merger.push(event)
        for pkt in emitted:
            self._dispatch_packet(pkt)

    def _on_pnp_remove(self) -> None:
        self._stopped_by_pnp_remove = True
        self._stop_event.set()

    def _drain_loop(self) -> None:
        while not self._stop_event.wait(timeout=0.005):
            now_us = self._calibrator.now_mono_us()
            with self._lock:
                emitted = self._merger.drain_ready(now_us)
                if self._jsonl_dirty and self._jsonl_fh is not None:
                    now_ns = time.monotonic_ns()
                    if now_ns - self._last_jsonl_flush_ns >= 250_000_000:
                        try:
                            self._jsonl_fh.flush()
                        except OSError:
                            pass
                        self._jsonl_dirty = False
                        self._last_jsonl_flush_ns = now_ns
            for pkt in emitted:
                self._dispatch_packet(pkt)

    def _dispatch_packet(self, pkt: UnifiedPacket) -> None:
        if self.config.phases is not None and pkt.phase not in self.config.phases:
            return
        with self._lock:
            if self._buffer.maxlen != 0:
                if len(self._buffer) == self._buffer.maxlen and self._buffer:
                    self._buffer_bytes -= _packet_mem_bytes(self._buffer[0])
                self._buffer.append(pkt)
                self._buffer_bytes += _packet_mem_bytes(pkt)
                while (
                    self.config.max_buffer_bytes > 0
                    and self._buffer_bytes > self.config.max_buffer_bytes
                    and len(self._buffer) > 1
                ):
                    evicted = self._buffer.popleft()
                    self._buffer_bytes -= _packet_mem_bytes(evicted)
            self._total_packets += 1
            self._phase_counts[pkt.phase.value] += 1
            if pkt.is_error:
                self._error_count += 1
                if len(self._error_preview) < 10:
                    self._error_preview.append(
                        {
                            "seq": pkt.seq,
                            "phase": pkt.phase.value,
                            "desc": pkt.desc,
                            "rel_us": round(pkt.rel_us, 3),
                        }
                    )
            if self._jsonl_fh is not None:
                self._jsonl_fh.write(self._jsonl_fmt.format_packet(pkt) + "\n")
                self._jsonl_dirty = True
            subs = list(self._subscribers)

        for cb in subs:
            cb(pkt)

    def _cleanup_resources(self) -> None:
        if self._trace_dir_active is not None:
            self._toggle_trace_dir(self._trace_dir_active, enable=False)
        for worker in (self._pnp_worker, self._scsi_worker, self._usb_worker):
            if worker is not None:
                try:
                    worker.close()
                except OSError:
                    pass
        self._usb_worker = None
        self._scsi_worker = None
        self._pnp_worker = None

        if self._jsonl_fh is not None:
            try:
                self._jsonl_fh.flush()
                self._jsonl_fh.close()
            except OSError:
                pass
            self._jsonl_fh = None

        if self._flock_fh is not None:
            try:
                fcntl.flock(self._flock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._flock_fh.close()
            except OSError:
                pass
            self._flock_fh = None
