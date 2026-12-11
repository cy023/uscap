"""Frozen core data contracts for uscap (Single Source of Truth)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

try:
    from enum import StrEnum
except ImportError:  # pragma: no cover - Python 3.10 compatibility

    class StrEnum(str, Enum):
        def __str__(self) -> str:
            return self.value


Layer = Literal["USB", "SCSI", "SYS"]
TransportProtocol = Literal["BOT", "UASP", "UNKNOWN"]


class Phase(StrEnum):
    """Protocol phase across USB transport, SCSI command/status, and System layers."""

    CTL = "CTL"
    IN = "IN"
    OUT = "OUT"
    ISOC = "ISOC"
    USTS = "USTS"
    RESET = "RESET"
    CDB = "CDB"
    SCSI = "SCSI"
    SENSE = "SENSE"
    SSTS = "SSTS"
    SPSTS = "SPSTS"
    OK = "ok"
    ERRNO = "ERRNO"
    PNP = "PNP"


@dataclass(slots=True)
class UnifiedPacket:
    """Normalized packet emitted onto the unified CLOCK_MONOTONIC timeline."""

    seq: int
    ts_us: int
    rel_us: float
    delta_us: float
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts_us": self.ts_us,
            "rel_us": round(self.rel_us, 3),
            "delta_us": round(self.delta_us, 3),
            "layer": self.layer,
            "dev": self.dev,
            "ep": self.ep,
            "tag": self.tag,
            "phase": self.phase.value,
            "raw_hex": self.raw_hex,
            "full_len": self.full_len,
            "desc": self.desc,
            "details": dict(self.details),
            "is_error": self.is_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UnifiedPacket:
        return cls(
            seq=int(data["seq"]),
            ts_us=int(data["ts_us"]),
            rel_us=float(data["rel_us"]),
            delta_us=float(data["delta_us"]),
            layer=data["layer"],
            dev=str(data["dev"]),
            ep=data.get("ep"),
            tag=int(data["tag"]) if data.get("tag") is not None else None,
            phase=Phase(data["phase"]),
            raw_hex=str(data["raw_hex"]),
            full_len=int(data["full_len"]),
            desc=str(data["desc"]),
            details={str(k): str(v) for k, v in (data.get("details") or {}).items()},
            is_error=bool(data.get("is_error", False)),
        )


@dataclass(slots=True)
class StorageDevice:
    """Mapped USB Mass Storage device discovered from /sys."""

    vid: str
    pid: str
    bus: int
    addr: int
    port_path: str
    usb_speed: str = ""
    manufacturer: str = ""
    product: str = ""
    serial: str = ""
    interface_subclass: str = ""
    interface_protocol: str = ""
    driver: str = ""
    protocol: TransportProtocol = "UNKNOWN"
    scsi_host: int | None = None
    scsi_luns: list[str] = field(default_factory=list)
    sd_nodes: list[str] = field(default_factory=list)
    sg_nodes: list[str] = field(default_factory=list)
    node_to_lun: dict[str, str] = field(default_factory=dict)

    @property
    def vid_pid(self) -> str:
        return f"{self.vid}:{self.pid}"

    @property
    def dev_id(self) -> str:
        return f"{self.bus}.{self.addr}"

    @property
    def sd_node(self) -> str | None:
        return self.sd_nodes[0] if self.sd_nodes else None

    @property
    def sg_node(self) -> str | None:
        return self.sg_nodes[0] if self.sg_nodes else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "vid": self.vid,
            "pid": self.pid,
            "vid_pid": self.vid_pid,
            "bus": self.bus,
            "addr": self.addr,
            "dev_id": self.dev_id,
            "port_path": self.port_path,
            "usb_speed": self.usb_speed,
            "manufacturer": self.manufacturer,
            "product": self.product,
            "serial": self.serial,
            "interface_subclass": self.interface_subclass,
            "interface_protocol": self.interface_protocol,
            "driver": self.driver,
            "protocol": self.protocol,
            "scsi_host": self.scsi_host,
            "scsi_luns": list(self.scsi_luns),
            "sd_nodes": list(self.sd_nodes),
            "sg_nodes": list(self.sg_nodes),
            "sd_node": self.sd_node,
            "sg_node": self.sg_node,
        }
