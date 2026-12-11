#!/usr/bin/env python3
"""Safe read-only SG_IO fault-injection script for triggering CHECK CONDITION + SENSE.

Never sends write, format, or unmap commands. Requires explicit --sg and --confirm flags.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import os
import struct
import sys

from uscap.parser import SCSI_STATUS_CODES, decode_sense

SG_IO = 0x2285
SG_DXFER_NONE = -1
SG_DXFER_FROM_DEV = -3


class SgIoHdr(ctypes.Structure):
    """Linux struct sg_io_hdr (/usr/include/scsi/sg.h)."""

    _fields_ = [
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    ]


def send_sg_io(
    fd: int,
    cdb: bytes,
    *,
    dxfer_len: int = 0,
    timeout_ms: int = 5000,
) -> tuple[int, int, int, bytes, bytes]:
    """Execute a strictly read-only or no-data SG_IO command."""
    cmd_buf = (ctypes.c_ubyte * len(cdb))(*cdb)
    sense_buf = (ctypes.c_ubyte * 64)()
    data_buf = (ctypes.c_ubyte * dxfer_len)() if dxfer_len > 0 else None

    hdr = SgIoHdr()
    hdr.interface_id = ord("S")
    hdr.dxfer_direction = SG_DXFER_FROM_DEV if dxfer_len > 0 else SG_DXFER_NONE
    hdr.cmd_len = len(cdb)
    hdr.mx_sb_len = len(sense_buf)
    hdr.dxfer_len = dxfer_len
    hdr.dxferp = ctypes.addressof(data_buf) if data_buf is not None else 0
    hdr.cmdp = ctypes.addressof(cmd_buf)
    hdr.sbp = ctypes.addressof(sense_buf)
    hdr.timeout = timeout_ms

    fcntl.ioctl(fd, SG_IO, hdr, True)
    sense_bytes = bytes(sense_buf[: hdr.sb_len_wr])
    data_bytes = bytes(data_buf) if data_buf is not None else b""
    return int(hdr.status), int(hdr.host_status), int(hdr.driver_status), sense_bytes, data_bytes


def build_fault_cdb(fd: int, mode: str) -> tuple[bytes, int]:
    """Return a non-destructive read-only CDB designed to trigger CHECK CONDITION."""
    if mode == "invalid-cdb":
        # Vendor/reserved invalid opcode 0xFF -> ILLEGAL REQUEST (05/20/00)
        return bytes([0xFF, 0x00, 0x00, 0x00, 0x00, 0x00]), 0
    if mode == "bad-vpd":
        # INQUIRY with EVPD=1 and unsupported page 0xFE -> INVALID FIELD IN CDB (05/24/00)
        return bytes([0x12, 0x01, 0xFE, 0x00, 0x24, 0x00]), 36
    if mode == "oob-read":
        # First query READ CAPACITY(10) to find max LBA, then read past end -> (05/21/00)
        rc_cdb = bytes([0x25, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
        status, _, _, _, cap_data = send_sg_io(fd, rc_cdb, dxfer_len=8)
        if status == 0 and len(cap_data) >= 8:
            last_lba = struct.unpack(">I", cap_data[:4])[0]
            oob_lba = min(0xFFFFFFFF, last_lba + 1000)
        else:
            oob_lba = 0xFFFFFFFE
        return struct.pack(">BBIBHB", 0x28, 0x00, oob_lba, 0x00, 1, 0x00), 512
    raise ValueError(f"Unsupported mode: {mode}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safe read-only SG_IO fault injector for triggering CHECK CONDITION + SENSE."
    )
    parser.add_argument(
        "--sg",
        required=True,
        help="Target SCSI generic node (e.g. /dev/sg0). Required; never auto-guessed.",
    )
    parser.add_argument(
        "--mode",
        choices=("invalid-cdb", "bad-vpd", "oob-read"),
        default="invalid-cdb",
        help="Non-destructive read-only fault mode (default: invalid-cdb).",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required explicit confirmation before sending SG_IO to hardware.",
    )
    args = parser.parse_args(argv)

    if not args.confirm:
        print(
            "Refusing to send SG_IO without --confirm. "
            f"Verify '{args.sg}' is your test USB drive and re-run with --confirm.",
            file=sys.stderr,
        )
        return 2

    if not args.sg.startswith("/dev/sg"):
        print(f"Refusing non-sg path '{args.sg}'. Expected /dev/sg<N>.", file=sys.stderr)
        return 2

    fd = os.open(args.sg, os.O_RDWR)
    try:
        cdb, dxfer_len = build_fault_cdb(fd, args.mode)
        cdb_hex = " ".join(f"{b:02x}" for b in cdb)
        print(f"Sending read-only {args.mode} CDB to {args.sg}: {cdb_hex}")
        status, host_status, driver_status, sense_bytes, _ = send_sg_io(
            fd, cdb, dxfer_len=dxfer_len
        )
    finally:
        os.close(fd)

    status_name = SCSI_STATUS_CODES.get(status, f"0x{status:02x}")
    print(f"SCSI Status : 0x{status:02x} ({status_name})")
    print(f"Host Status : 0x{host_status:04x} | Driver Status: 0x{driver_status:04x}")
    if sense_bytes:
        info = decode_sense(sense_bytes)
        print(f"Sense Raw   : {' '.join(f'{b:02x}' for b in sense_bytes)}")
        print(f"Sense Decode: {info.summary}")
    else:
        print("Sense Raw   : (none)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
