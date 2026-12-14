"""Offline protocol decoders for SCSI CDB, Sense Data, USB errno, Setup, BOT, and UASP."""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field


@dataclass(slots=True, frozen=True)
class DecodedInfo:
    """Structured result emitted by every protocol decoder."""

    kind: str
    summary: str
    details: dict[str, str] = field(default_factory=dict)
    is_error: bool = False
    tag: int | None = None


_HEX_SEP_RE = re.compile(r"[\s,:\-]+")
_BE_U16 = struct.Struct(">H")
_BE_U32 = struct.Struct(">I")
_BE_U64 = struct.Struct(">Q")

# Core SCSI SPC/SBC CDB opcodes
SCSI_OPCODES: dict[int, str] = {
    0x00: "TEST UNIT READY",
    0x03: "REQUEST SENSE",
    0x04: "FORMAT UNIT",
    0x08: "READ(6)",
    0x0A: "WRITE(6)",
    0x12: "INQUIRY",
    0x15: "MODE SELECT(6)",
    0x1A: "MODE SENSE(6)",
    0x1B: "START STOP UNIT",
    0x1E: "PREVENT ALLOW MEDIUM REMOVAL",
    0x23: "READ FORMAT CAPACITIES",
    0x25: "READ CAPACITY(10)",
    0x28: "READ(10)",
    0x2A: "WRITE(10)",
    0x2F: "VERIFY(10)",
    0x35: "SYNCHRONIZE CACHE(10)",
    0x42: "UNMAP",
    0x43: "READ TOC/PMA/ATIP",
    0x46: "GET CONFIGURATION",
    0x4A: "GET EVENT STATUS NOTIFICATION",
    0x55: "MODE SELECT(10)",
    0x5A: "MODE SENSE(10)",
    0x85: "ATA PASS-THROUGH(16)",
    0x88: "READ(16)",
    0x8A: "WRITE(16)",
    0x8F: "VERIFY(16)",
    0x91: "SYNCHRONIZE CACHE(16)",
    0x9E: "SERVICE ACTION IN(16)",
    0xA0: "REPORT LUNS",
    0xA1: "ATA PASS-THROUGH(12)",
    0xA8: "READ(12)",
    0xAA: "WRITE(12)",
}

# SCSI SAM Status Codes (for ftrace and UASP Sense IU)
SCSI_STATUS_CODES: dict[int, str] = {
    0x00: "GOOD",
    0x02: "CHECK CONDITION",
    0x04: "CONDITION MET",
    0x08: "BUSY",
    0x18: "RESERVATION CONFLICT",
    0x28: "TASK SET FULL",
    0x30: "ACA ACTIVE",
    0x40: "TASK ABORTED",
}

# All 16 SPC Sense Keys (0x00 - 0x0F)
SENSE_KEYS: dict[int, str] = {
    0x00: "NO SENSE",
    0x01: "RECOVERED ERROR",
    0x02: "NOT READY",
    0x03: "MEDIUM ERROR",
    0x04: "HARDWARE ERROR",
    0x05: "ILLEGAL REQUEST",
    0x06: "UNIT ATTENTION",
    0x07: "DATA PROTECT",
    0x08: "BLANK CHECK",
    0x09: "VENDOR SPECIFIC",
    0x0A: "COPY ABORTED",
    0x0B: "ABORTED COMMAND",
    0x0C: "RESERVED",
    0x0D: "VOLUME OVERFLOW",
    0x0E: "MISCOMPARE",
    0x0F: "COMPLETED",
}

# Common SPC/SBC ASC/ASCQ definitions (~40 frequent USB storage errors)
ASC_ASCQ_TABLE: dict[tuple[int, int], str] = {
    (0x00, 0x00): "NO ADDITIONAL SENSE INFORMATION",
    (0x02, 0x00): "NO SEEK COMPLETE",
    (0x04, 0x00): "LOGICAL UNIT NOT READY, CAUSE NOT REPORTABLE",
    (0x04, 0x01): "LOGICAL UNIT IS IN PROCESS OF BECOMING READY",
    (0x04, 0x02): "LOGICAL UNIT NOT READY, INITIALIZING COMMAND REQUIRED",
    (0x04, 0x03): "LOGICAL UNIT NOT READY, MANUAL INTERVENTION REQUIRED",
    (0x04, 0x04): "LOGICAL UNIT NOT READY, FORMAT IN PROGRESS",
    (0x04, 0x09): "LOGICAL UNIT NOT READY, SELF-TEST IN PROGRESS",
    (0x08, 0x00): "LOGICAL UNIT COMMUNICATION FAILURE",
    (0x08, 0x01): "LOGICAL UNIT COMMUNICATION TIME-OUT",
    (0x08, 0x03): "LOGICAL UNIT COMMUNICATION CRC ERROR",
    (0x0B, 0x00): "WARNING",
    (0x0C, 0x00): "WRITE ERROR",
    (0x10, 0x00): "ID CRC OR ECC ERROR",
    (0x11, 0x00): "UNRECOVERED READ ERROR",
    (0x11, 0x04): "UNRECOVERED READ ERROR - AUTO REALLOCATE FAILED",
    (0x14, 0x01): "RECORD NOT FOUND",
    (0x17, 0x01): "RECOVERED DATA WITH RETRIES",
    (0x18, 0x00): "RECOVERED DATA WITH ERROR CORRECTION APPLIED",
    (0x1A, 0x00): "PARAMETER LIST LENGTH ERROR",
    (0x20, 0x00): "INVALID COMMAND OPERATION CODE",
    (0x21, 0x00): "LOGICAL BLOCK ADDRESS OUT OF RANGE",
    (0x24, 0x00): "INVALID FIELD IN CDB",
    (0x25, 0x00): "LOGICAL UNIT NOT SUPPORTED",
    (0x26, 0x00): "INVALID FIELD IN PARAMETER LIST",
    (0x27, 0x00): "WRITE PROTECTED",
    (0x27, 0x01): "HARDWARE WRITE PROTECTED",
    (0x27, 0x02): "LOGICAL UNIT SOFTWARE WRITE PROTECTED",
    (0x28, 0x00): "NOT READY TO READY CHANGE, MEDIUM MAY HAVE CHANGED",
    (0x29, 0x00): "POWER ON, RESET, OR BUS DEVICE RESET OCCURRED",
    (0x29, 0x01): "POWER ON OCCURRED",
    (0x29, 0x02): "SCSI BUS RESET OCCURRED",
    (0x29, 0x03): "BUS DEVICE RESET FUNCTION OCCURRED",
    (0x29, 0x04): "DEVICE INTERNAL RESET",
    (0x2A, 0x01): "MODE PARAMETERS CHANGED",
    (0x2A, 0x09): "CAPACITY DATA HAS CHANGED",
    (0x30, 0x00): "INCOMPATIBLE MEDIUM INSTALLED",
    (0x31, 0x00): "MEDIUM FORMAT CORRUPTED",
    (0x3A, 0x00): "MEDIUM NOT PRESENT",
    (0x3A, 0x01): "MEDIUM NOT PRESENT - TRAY CLOSED",
    (0x3A, 0x02): "MEDIUM NOT PRESENT - TRAY OPEN",
    (0x3F, 0x03): "INQUIRY DATA HAS CHANGED",
    (0x44, 0x00): "INTERNAL TARGET FAILURE",
    (0x47, 0x00): "SCSI PARITY ERROR",
    (0x4B, 0x00): "DATA PHASE ERROR",
    (0x4E, 0x00): "OVERLAPPED COMMANDS ATTEMPTED",
    (0x53, 0x02): "MEDIUM REMOVAL PREVENTED",
}


def parse_hex_bytes(hex_str: str) -> bytes:
    """Parse hex bytes separated by spaces, colons, commas, hyphens, newlines, or 0x prefixes."""
    text = hex_str.strip()
    if not text:
        raise ValueError("Hex string is empty.")

    tokens = [tok for tok in _HEX_SEP_RE.split(text) if tok]
    cleaned_parts: list[str] = []
    for tok in tokens:
        if tok.lower().startswith("0x"):
            tok = tok[2:]
        if not tok:
            raise ValueError(f"Invalid hex token in '{hex_str}'.")
        if len(tok) == 1:
            tok = f"0{tok}"
        cleaned_parts.append(tok)

    joined = "".join(cleaned_parts)
    if len(joined) % 2 != 0:
        raise ValueError(f"Odd number of hex nibbles in '{hex_str}'.")
    try:
        return bytes.fromhex(joined)
    except ValueError as exc:
        raise ValueError(f"Invalid hex characters in '{hex_str}'.") from exc


def decode_cdb(data: bytes) -> DecodedInfo:
    """Decode a SCSI Command Descriptor Block (CDB) into summary + structured fields."""
    if not data:
        return DecodedInfo(kind="CDB", summary="EMPTY CDB", details={"length": "0"})

    opcode = data[0]
    name = SCSI_OPCODES.get(opcode, f"UNKNOWN_CMD (0x{opcode:02x})")
    details: dict[str, str] = {
        "opcode": f"0x{opcode:02x}",
        "command": name,
        "cdb_len": str(len(data)),
    }
    summary = name

    if opcode == 0x03:  # REQUEST SENSE
        if len(data) >= 5:
            details["desc_format"] = str(data[1] & 0x01)
            details["alloc_len"] = str(data[4])
            summary = f"{name} (len={data[4]})"
        else:
            details["truncated"] = "expected >= 6 bytes"

    elif opcode == 0x12:  # INQUIRY
        if len(data) >= 5:
            evpd = data[1] & 0x01
            page_code = data[2]
            alloc_len = _BE_U16.unpack_from(data, 3)[0]
            details["evpd"] = str(evpd)
            details["page_code"] = f"0x{page_code:02x}"
            details["alloc_len"] = str(alloc_len)
            if evpd:
                summary = f"{name} (EVPD=0x{page_code:02x}, len={alloc_len})"
            else:
                summary = f"{name} (len={alloc_len})"
        else:
            details["truncated"] = "expected >= 6 bytes"

    elif opcode == 0x1A:  # MODE SENSE(6)
        if len(data) >= 5:
            page_code = data[2] & 0x3F
            details["pc"] = str((data[2] >> 6) & 0x03)
            details["page_code"] = f"0x{page_code:02x}"
            details["alloc_len"] = str(data[4])
            summary = f"{name} (page=0x{page_code:02x}, len={data[4]})"
        else:
            details["truncated"] = "expected >= 6 bytes"

    elif opcode == 0x1B:  # START STOP UNIT
        if len(data) >= 5:
            loej = (data[4] >> 1) & 0x01
            start = data[4] & 0x01
            details["immed"] = str(data[1] & 0x01)
            details["loej"] = str(loej)
            details["start"] = str(start)
            summary = f"{name} (start={start}, loej={loej})"
        else:
            details["truncated"] = "expected >= 6 bytes"

    elif opcode in (0x28, 0x2A, 0x35):  # READ(10), WRITE(10), SYNCHRONIZE CACHE(10)
        if len(data) >= 9:
            lba = _BE_U32.unpack_from(data, 2)[0]
            blocks = _BE_U16.unpack_from(data, 7)[0]
            details["lba"] = str(lba)
            details["blocks"] = str(blocks)
            summary = f"{name} (LBA={lba}, blocks={blocks})"
        else:
            details["truncated"] = "expected >= 10 bytes"

    elif opcode == 0x42:  # UNMAP
        if len(data) >= 9:
            param_len = _BE_U16.unpack_from(data, 7)[0]
            details["anchor"] = str(data[1] & 0x01)
            details["param_len"] = str(param_len)
            summary = f"{name} (param_len={param_len})"
        else:
            details["truncated"] = "expected >= 10 bytes"

    elif opcode == 0x5A:  # MODE SENSE(10)
        if len(data) >= 9:
            page_code = data[2] & 0x3F
            alloc_len = _BE_U16.unpack_from(data, 7)[0]
            details["pc"] = str((data[2] >> 6) & 0x03)
            details["page_code"] = f"0x{page_code:02x}"
            details["alloc_len"] = str(alloc_len)
            summary = f"{name} (page=0x{page_code:02x}, len={alloc_len})"
        else:
            details["truncated"] = "expected >= 10 bytes"

    elif opcode in (0x88, 0x8A):  # READ(16), WRITE(16)
        if len(data) >= 14:
            lba = _BE_U64.unpack_from(data, 2)[0]
            blocks = _BE_U32.unpack_from(data, 10)[0]
            details["lba"] = str(lba)
            details["blocks"] = str(blocks)
            summary = f"{name} (LBA={lba}, blocks={blocks})"
        else:
            details["truncated"] = "expected >= 16 bytes"

    elif opcode == 0x9E:  # SERVICE ACTION IN(16)
        if len(data) >= 14:
            sa = data[1] & 0x1F
            alloc_len = _BE_U32.unpack_from(data, 10)[0]
            details["service_action"] = f"0x{sa:02x}"
            details["alloc_len"] = str(alloc_len)
            if sa == 0x10:
                details["command"] = "READ CAPACITY(16)"
                summary = f"READ CAPACITY(16) (len={alloc_len})"
            else:
                summary = f"{name} (SA=0x{sa:02x}, len={alloc_len})"
        else:
            details["truncated"] = "expected >= 16 bytes"

    elif opcode == 0xA0:  # REPORT LUNS
        if len(data) >= 10:
            alloc_len = _BE_U32.unpack_from(data, 6)[0]
            details["select_report"] = f"0x{data[2]:02x}"
            details["alloc_len"] = str(alloc_len)
            summary = f"{name} (len={alloc_len})"
        else:
            details["truncated"] = "expected >= 12 bytes"

    elif opcode == 0xA1:  # ATA PASS-THROUGH(12)
        if len(data) >= 10:
            ata_cmd = data[9]
            details["protocol"] = str((data[1] >> 1) & 0x0F)
            details["ata_cmd"] = f"0x{ata_cmd:02x}"
            summary = f"{name} (cmd=0x{ata_cmd:02x})"
        else:
            details["truncated"] = "expected >= 12 bytes"

    elif opcode == 0x85:  # ATA PASS-THROUGH(16)
        if len(data) >= 15:
            ata_cmd = data[14]
            details["protocol"] = str((data[1] >> 1) & 0x0F)
            details["ata_cmd"] = f"0x{ata_cmd:02x}"
            summary = f"{name} (cmd=0x{ata_cmd:02x})"
        else:
            details["truncated"] = "expected >= 16 bytes"

    return DecodedInfo(kind="CDB", summary=summary, details=details, is_error=False)


def decode_sense_tuple(
    sense_key: int,
    asc: int,
    ascq: int,
    *,
    source: str | None = None,
) -> DecodedInfo:
    """Decode normalized (sense_key, asc, ascq) tuple (e.g., from Linux ftrace)."""
    sk = sense_key & 0x0F
    sk_name = SENSE_KEYS.get(sk, f"KEY_0x{sk:02x}")
    asc_desc = ASC_ASCQ_TABLE.get((asc, ascq), f"ASC=0x{asc:02x} ASCQ=0x{ascq:02x}")

    details: dict[str, str] = {
        "sense_key": f"0x{sk:02x} ({sk_name})",
        "asc": f"0x{asc:02x}",
        "ascq": f"0x{ascq:02x}",
        "asc_ascq": f"0x{asc:02x}/0x{ascq:02x}",
        "asc_desc": asc_desc,
    }
    if source:
        details["source"] = source

    summary = f"{sk_name} / {asc_desc}"
    is_error = sk not in (0x00, 0x01)
    return DecodedInfo(kind="SENSE", summary=summary, details=details, is_error=is_error)


def decode_sense(data: bytes) -> DecodedInfo:
    """Decode Fixed (0x70/0x71) or Descriptor (0x72/0x73) SCSI Sense Data bytes."""
    if not data:
        return DecodedInfo(kind="SENSE", summary="EMPTY SENSE", details={"length": "0"})

    resp_code = data[0] & 0x7F
    valid = (data[0] >> 7) & 0x01

    if resp_code in (0x70, 0x71):
        fmt = "Fixed (current)" if resp_code == 0x70 else "Fixed (deferred)"
        sense_key = data[2] & 0x0F if len(data) >= 3 else 0
        asc = data[12] if len(data) >= 13 else 0
        ascq = data[13] if len(data) >= 14 else 0
        base = decode_sense_tuple(sense_key, asc, ascq)
        details = {
            "response_code": f"0x{resp_code:02x}",
            "format": fmt,
            "valid": str(valid),
            **base.details,
        }
        if len(data) >= 8:
            details["additional_len"] = str(data[7])
        if len(data) < 14:
            details["truncated"] = f"only {len(data)} bytes (expected >= 14)"
        return DecodedInfo(
            kind="SENSE",
            summary=base.summary,
            details=details,
            is_error=base.is_error,
        )

    if resp_code in (0x72, 0x73):
        fmt = "Descriptor (current)" if resp_code == 0x72 else "Descriptor (deferred)"
        sense_key = data[1] & 0x0F if len(data) >= 2 else 0
        asc = data[2] if len(data) >= 3 else 0
        ascq = data[3] if len(data) >= 4 else 0
        base = decode_sense_tuple(sense_key, asc, ascq)
        details = {
            "response_code": f"0x{resp_code:02x}",
            "format": fmt,
            **base.details,
        }
        if len(data) >= 8:
            details["additional_len"] = str(data[7])
        if len(data) < 4:
            details["truncated"] = f"only {len(data)} bytes (expected >= 4)"
        return DecodedInfo(
            kind="SENSE",
            summary=base.summary,
            details=details,
            is_error=base.is_error,
        )

    return DecodedInfo(
        kind="SENSE",
        summary=f"UNKNOWN SENSE FORMAT (0x{resp_code:02x})",
        details={"response_code": f"0x{resp_code:02x}", "length": str(len(data))},
        is_error=True,
    )


# Linux negative USB URB status codes -> (name, usb_meaning, bushound_equiv, is_error)
USB_ERRNO_TABLE: dict[int, tuple[str, str, str, bool]] = {
    0: ("OK", "Transfer completed normally", "USBD_STATUS_SUCCESS", False),
    -32: (
        "EPIPE (STALL)",
        "Endpoint returned STALL handshake (common in BOT error recovery)",
        "USBD_STATUS_STALL_PID",
        True,
    ),
    -110: ("ETIMEDOUT", "Device did not respond before timeout", "USBD_STATUS_TIMEOUT", True),
    -71: (
        "EPROTO",
        "Bitstuff error, bad packet format, or physical bus error",
        "USBD_STATUS_XACT_ERROR",
        True,
    ),
    -84: ("EILSEQ", "CRC mismatch or missing device response", "USBD_STATUS_CRC", True),
    -75: (
        "EOVERFLOW",
        "Device sent more data than requested (babble)",
        "USBD_STATUS_BABBLE_DETECTED",
        True,
    ),
    -104: ("ECONNRESET", "URB asynchronously unlinked/canceled", "USBD_STATUS_CANCELED", True),
    -2: ("ENOENT", "URB synchronously unlinked/canceled", "USBD_STATUS_CANCELED", True),
    -108: (
        "ESHUTDOWN",
        "Device or host controller was shut down/removed",
        "STATUS_DEVICE_NOT_CONNECTED",
        True,
    ),
    -19: ("ENODEV", "Device disconnected", "STATUS_DEVICE_NOT_CONNECTED", True),
    -121: (
        "EREMOTEIO",
        "Short packet (fewer bytes transferred than requested)",
        "SHORT_PACKET",
        False,
    ),
    -115: ("EINPROGRESS", "URB is still active in HCD", "PENDING", False),
}

_USB_DESCRIPTOR_TYPES: dict[int, str] = {
    0x01: "DEVICE",
    0x02: "CONFIGURATION",
    0x03: "STRING",
    0x04: "INTERFACE",
    0x05: "ENDPOINT",
    0x06: "DEVICE_QUALIFIER",
    0x0F: "BOS",
    0x29: "HUB",
    0x2A: "SS_HUB",
}

_USB_STD_REQUESTS: dict[int, str] = {
    0x00: "GET_STATUS",
    0x01: "CLEAR_FEATURE",
    0x03: "SET_FEATURE",
    0x05: "SET_ADDRESS",
    0x06: "GET_DESCRIPTOR",
    0x07: "SET_DESCRIPTOR",
    0x08: "GET_CONFIGURATION",
    0x09: "SET_CONFIGURATION",
    0x0A: "GET_INTERFACE",
    0x0B: "SET_INTERFACE",
    0x0C: "SYNCH_FRAME",
}

_CBW_STRUCT = struct.Struct("<IIIBBB16s")
_CSW_STRUCT = struct.Struct("<IIIB")
_CBW_SIGNATURE = 0x43425355  # 'USBC' little-endian
_CSW_SIGNATURE = 0x53425355  # 'USBS' little-endian

_CSW_STATUS_NAMES: dict[int, str] = {
    0x00: "Command Passed",
    0x01: "Command Failed",
    0x02: "Phase Error",
}

_UASP_TMF_NAMES: dict[int, str] = {
    0x01: "ABORT_TASK",
    0x02: "ABORT_TASK_SET",
    0x04: "CLEAR_TASK_SET",
    0x08: "LOGICAL_UNIT_RESET",
    0x10: "I_T_NEXUS_RESET",
    0x40: "CLEAR_ACA",
    0x80: "QUERY_TASK",
    0x81: "QUERY_TASK_SET",
    0x82: "QUERY_ASYNC_EVENT",
}

_UASP_RC_NAMES: dict[int, str] = {
    0x00: "RC_TMF_COMPLETE",
    0x02: "RC_INVALID_INFO_UNIT",
    0x04: "RC_TMF_NOT_SUPPORTED",
    0x05: "RC_TMF_FAILED",
    0x08: "RC_TMF_SUCCEEDED",
    0x09: "RC_INCORRECT_LUN",
    0x0A: "RC_OVERLAPPED_TAG",
}


def format_endpoint(ep_addr: int) -> str:
    """Format a USB endpoint address byte (e.g. 0x81 -> 'EP1 IN', 0x02 -> 'EP2 OUT')."""
    ep_num = ep_addr & 0x0F
    if ep_num == 0:
        return "EP0"
    direction = "IN" if (ep_addr & 0x80) else "OUT"
    return f"EP{ep_num} {direction}"


def decode_usb_errno(status: int) -> DecodedInfo:
    """Translate Linux negative USB URB status errno with USB/Bus Hound semantics."""
    entry = USB_ERRNO_TABLE.get(status)
    if entry is not None:
        name, meaning, bh_equiv, is_err = entry
        summary = name if status == 0 else f"{status} {name}"
        return DecodedInfo(
            kind="USTS",
            summary=summary,
            details={
                "errno": str(status),
                "name": name,
                "usb_meaning": meaning,
                "bushound_equiv": bh_equiv,
            },
            is_error=is_err,
        )

    is_err = status != 0
    return DecodedInfo(
        kind="USTS",
        summary=f"{status} UNKNOWN_USB_ERRNO",
        details={
            "errno": str(status),
            "name": "UNKNOWN",
            "usb_meaning": "Unmapped Linux USB URB status code",
            "bushound_equiv": "USBD_STATUS_ERROR",
        },
        is_error=is_err,
    )


def decode_usb_setup(setup: bytes) -> DecodedInfo:
    """Decode an 8-byte USB EP0 Control Setup packet."""
    if len(setup) < 8:
        return DecodedInfo(
            kind="CTL",
            summary=f"TRUNCATED SETUP ({len(setup)}B)",
            details={"length": str(len(setup))},
        )

    bm_req_type, b_request, w_value, w_index, w_length = struct.unpack("<BBHHH", setup[:8])
    req_type = (bm_req_type >> 5) & 0x03  # 0=Std, 1=Class, 2=Vendor
    recipient = bm_req_type & 0x1F  # 0=Dev, 1=Iface, 2=EP, 3=Other

    details: dict[str, str] = {
        "bmRequestType": f"0x{bm_req_type:02x}",
        "bRequest": f"0x{b_request:02x}",
        "wValue": f"0x{w_value:04x}",
        "wIndex": f"0x{w_index:04x}",
        "wLength": str(w_length),
    }

    # BOT Class-Specific Requests (USB MSC BOT 1.0 §3.1, §3.2)
    if bm_req_type == 0x21 and b_request == 0xFF:
        details["request"] = "BULK_ONLY_MASS_STORAGE_RESET"
        return DecodedInfo(
            kind="CTL",
            summary=f"BULK_ONLY_MASS_STORAGE_RESET (iface={w_index})",
            details=details,
            is_error=True,
        )
    if bm_req_type == 0xA1 and b_request == 0xFE:
        details["request"] = "GET_MAX_LUN"
        return DecodedInfo(
            kind="CTL",
            summary=f"GET_MAX_LUN (iface={w_index})",
            details=details,
            is_error=False,
        )

    # Hub Class Port Reset (SET_FEATURE PORT_RESET: 0x23, 0x03, wValue=0x0004)
    if bm_req_type == 0x23 and b_request == 0x03 and w_value == 0x0004:
        details["request"] = "SET_FEATURE(PORT_RESET)"
        details["port"] = str(w_index & 0xFF)
        return DecodedInfo(
            kind="CTL",
            summary=f"SET_FEATURE(PORT_RESET, port={w_index & 0xFF})",
            details=details,
            is_error=True,
        )

    # Standard USB Ch. 9 requests
    if req_type == 0:
        req_name = _USB_STD_REQUESTS.get(b_request, f"STD_REQ_0x{b_request:02x}")
        details["request"] = req_name

        if b_request == 0x06:  # GET_DESCRIPTOR
            desc_type = (w_value >> 8) & 0xFF
            desc_idx = w_value & 0xFF
            desc_name = _USB_DESCRIPTOR_TYPES.get(desc_type, f"0x{desc_type:02x}")
            details["descriptor_type"] = f"{desc_name} (0x{desc_type:02x})"
            details["descriptor_index"] = str(desc_idx)
            return DecodedInfo(
                kind="CTL",
                summary=f"GET_DESCRIPTOR ({desc_name}, len={w_length})",
                details=details,
            )

        if b_request == 0x01 and recipient == 2 and w_value == 0x0000:
            ep_label = format_endpoint(w_index & 0xFF)
            details["feature"] = "ENDPOINT_HALT"
            details["endpoint"] = ep_label
            return DecodedInfo(
                kind="CTL",
                summary=f"CLEAR_FEATURE(ENDPOINT_HALT) {ep_label}",
                details=details,
            )

        if b_request == 0x05:  # SET_ADDRESS
            details["address"] = str(w_value)
            return DecodedInfo(kind="CTL", summary=f"SET_ADDRESS ({w_value})", details=details)

        if b_request == 0x09:  # SET_CONFIGURATION
            details["configuration"] = str(w_value)
            return DecodedInfo(
                kind="CTL", summary=f"SET_CONFIGURATION ({w_value})", details=details
            )

        if b_request == 0x0B:  # SET_INTERFACE
            details["interface"] = str(w_index)
            details["alt_setting"] = str(w_value)
            return DecodedInfo(
                kind="CTL",
                summary=f"SET_INTERFACE (iface={w_index}, alt={w_value})",
                details=details,
            )

        return DecodedInfo(kind="CTL", summary=req_name, details=details)

    scope = "CLASS_REQ" if req_type == 1 else "VENDOR_REQ" if req_type == 2 else "CTRL_REQ"
    return DecodedInfo(
        kind="CTL",
        summary=f"{scope} (bReq=0x{b_request:02x}, wVal=0x{w_value:04x})",
        details=details,
    )


def decode_cbw(data: bytes) -> DecodedInfo | None:
    """Decode a 31-byte USB BOT Command Block Wrapper (signature 'USBC')."""
    if len(data) < _CBW_STRUCT.size:
        return None
    sig, tag, xfer_len, flags, lun, cb_len, cbwcb = _CBW_STRUCT.unpack_from(data, 0)
    if sig != _CBW_SIGNATURE:
        return None

    direction = "IN" if (flags & 0x80) else "OUT"
    clamped_len = max(0, min(cb_len, 16))
    cdb_bytes = cbwcb[:clamped_len]
    cdb_info = decode_cdb(cdb_bytes)

    details: dict[str, str] = {
        "signature": "USBC",
        "tag": f"0x{tag:08x} ({tag})",
        "transfer_len": str(xfer_len),
        "direction": direction,
        "lun": str(lun & 0x0F),
        "cb_len": str(cb_len),
        "cdb_hex": " ".join(f"{b:02x}" for b in cdb_bytes),
    }
    for k, v in cdb_info.details.items():
        details[f"cdb_{k}"] = v

    return DecodedInfo(
        kind="CBW",
        summary=f"CBW {cdb_info.summary} ({direction}, {xfer_len}B)",
        details=details,
        is_error=False,
        tag=tag,
    )


def decode_csw(data: bytes) -> DecodedInfo | None:
    """Decode a 13-byte USB BOT Command Status Wrapper (signature 'USBS')."""
    if len(data) < _CSW_STRUCT.size:
        return None
    sig, tag, residue, status = _CSW_STRUCT.unpack_from(data, 0)
    if sig != _CSW_SIGNATURE:
        return None

    status_name = _CSW_STATUS_NAMES.get(status, f"Reserved (0x{status:02x})")
    is_err = status != 0x00
    details: dict[str, str] = {
        "signature": "USBS",
        "tag": f"0x{tag:08x} ({tag})",
        "residue": str(residue),
        "status": f"0x{status:02x} ({status_name})",
    }
    summary = f"CSW {status_name}" if residue == 0 else f"CSW {status_name} (residue={residue})"
    return DecodedInfo(kind="CSW", summary=summary, details=details, is_error=is_err, tag=tag)


def decode_uasp_iu(data: bytes) -> DecodedInfo | None:
    """Decode a USB Attached SCSI Protocol (UASP) Information Unit (big-endian tag/len)."""
    if len(data) < 4:
        return None

    iu_id = data[0]
    tag = struct.unpack(">H", data[2:4])[0]
    details: dict[str, str] = {
        "iu_id": f"0x{iu_id:02x}",
        "tag": str(tag),
    }

    if iu_id == 0x01:  # Command IU (>= 32 bytes)
        if len(data) < 32:
            details["truncated"] = f"only {len(data)} bytes (expected >= 32)"
            return DecodedInfo(
                kind="UASP",
                summary=f"UASP Command IU (tag={tag}, truncated)",
                details=details,
                tag=tag,
            )
        prio_attr = data[4]
        add_cdb_bytes = (data[6] & 0xFC)  # Additional CDB length in bytes (multiple of 4)
        lun = data[8:16]
        cdb_end = min(len(data), 32 + add_cdb_bytes)
        cdb_bytes = data[16:cdb_end]
        cdb_info = decode_cdb(cdb_bytes)
        details["iu_type"] = "Command IU"
        details["prio_attr"] = f"0x{prio_attr:02x}"
        details["lun_hex"] = " ".join(f"{b:02x}" for b in lun)
        for k, v in cdb_info.details.items():
            details[f"cdb_{k}"] = v
        return DecodedInfo(
            kind="UASP",
            summary=f"UASP Command IU (tag={tag}): {cdb_info.summary}",
            details=details,
            is_error=False,
            tag=tag,
        )

    if iu_id == 0x03:  # Sense IU (>= 16 bytes; status==0 & len==0 is NORMAL GOOD completion!)
        if len(data) < 16:
            details["truncated"] = f"only {len(data)} bytes (expected >= 16)"
            return DecodedInfo(
                kind="UASP",
                summary=f"UASP Sense IU (tag={tag}, truncated)",
                details=details,
                tag=tag,
            )
        status_qual = struct.unpack(">H", data[4:6])[0]
        status = data[6]
        sense_len = struct.unpack(">H", data[14:16])[0]
        status_name = SCSI_STATUS_CODES.get(status, f"0x{status:02x}")
        details["iu_type"] = "Sense IU"
        details["status_qual"] = f"0x{status_qual:04x}"
        details["scsi_status"] = f"0x{status:02x} ({status_name})"
        details["sense_len"] = str(sense_len)

        is_err = status != 0x00 or sense_len > 0
        summary = f"UASP Sense IU (tag={tag}): {status_name}"
        if sense_len > 0 and len(data) > 16:
            sense_bytes = data[16 : 16 + sense_len]
            sense_info = decode_sense(sense_bytes)
            for k, v in sense_info.details.items():
                details[f"sense_{k}"] = v
            summary = f"UASP Sense IU (tag={tag}): {status_name} — {sense_info.summary}"
            is_err = is_err or sense_info.is_error
        return DecodedInfo(
            kind="UASP",
            summary=summary,
            details=details,
            is_error=is_err,
            tag=tag,
        )

    if iu_id == 0x04:  # Response IU (>= 8 bytes)
        if len(data) < 8:
            details["truncated"] = f"only {len(data)} bytes (expected >= 8)"
            return DecodedInfo(
                kind="UASP",
                summary=f"UASP Response IU (tag={tag}, truncated)",
                details=details,
                tag=tag,
            )
        rc = data[7]
        rc_name = _UASP_RC_NAMES.get(rc, f"0x{rc:02x}")
        is_err = rc not in (0x00, 0x08)
        details["iu_type"] = "Response IU"
        details["response_code"] = f"0x{rc:02x} ({rc_name})"
        return DecodedInfo(
            kind="UASP",
            summary=f"UASP Response IU (tag={tag}): {rc_name}",
            details=details,
            is_error=is_err,
            tag=tag,
        )

    if iu_id == 0x05:  # Task Management IU (>= 16 bytes)
        if len(data) < 16:
            details["truncated"] = f"only {len(data)} bytes (expected >= 16)"
            return DecodedInfo(
                kind="UASP",
                summary=f"UASP Task Mgmt IU (tag={tag}, truncated)",
                details=details,
                tag=tag,
            )
        func = data[4]
        task_tag = struct.unpack(">H", data[6:8])[0]
        func_name = _UASP_TMF_NAMES.get(func, f"0x{func:02x}")
        is_err = func in (0x01, 0x02, 0x04, 0x08, 0x10)
        details["iu_type"] = "Task Management IU"
        details["function"] = f"0x{func:02x} ({func_name})"
        details["task_tag"] = str(task_tag)
        return DecodedInfo(
            kind="UASP",
            summary=f"UASP Task Mgmt IU (tag={tag}): {func_name} (target_tag={task_tag})",
            details=details,
            is_error=is_err,
            tag=tag,
        )

    if iu_id in (0x06, 0x07):  # Read Ready / Write Ready IU (USB 2.0 UASP)
        iu_name = "Read Ready IU" if iu_id == 0x06 else "Write Ready IU"
        details["iu_type"] = iu_name
        return DecodedInfo(
            kind="UASP",
            summary=f"UASP {iu_name} (tag={tag})",
            details=details,
            is_error=False,
            tag=tag,
        )

    return None


def auto_decode(data: bytes, hint: str | None = None) -> DecodedInfo:
    """Automatically detect and decode CBW, CSW, Sense, UASP IU, USB Setup, or SCSI CDB."""
    norm_hint = hint.strip().lower() if hint else None
    if norm_hint == "cbw":
        res = decode_cbw(data)
        if res is not None:
            return res
        return DecodedInfo(kind="CBW", summary="INVALID CBW", details={"length": str(len(data))})
    if norm_hint == "csw":
        res = decode_csw(data)
        if res is not None:
            return res
        return DecodedInfo(kind="CSW", summary="INVALID CSW", details={"length": str(len(data))})
    if norm_hint == "sense":
        return decode_sense(data)
    if norm_hint == "cdb":
        return decode_cdb(data)
    if norm_hint == "uasp":
        res = decode_uasp_iu(data)
        if res is not None:
            return res
        return DecodedInfo(
            kind="UASP",
            summary="INVALID UASP IU",
            details={"length": str(len(data))},
        )
    if norm_hint in ("setup", "ctl"):
        return decode_usb_setup(data)

    # Auto-detection order: CBW -> CSW -> Sense (0x70..0x73) -> CDB
    if len(data) >= 31:
        cbw = decode_cbw(data)
        if cbw is not None:
            return cbw
    if len(data) >= 13:
        csw = decode_csw(data)
        if csw is not None:
            return csw
    if data and (data[0] & 0x7F) in (0x70, 0x71, 0x72, 0x73) and len(data) >= 4:
        return decode_sense(data)
    return decode_cdb(data)

