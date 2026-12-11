"""Linux /sys USB Mass Storage to SCSI topology scanner and target resolver."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from uscap.models import StorageDevice, TransportProtocol

_LUN_RE = re.compile(r"^\d+:\d+:\d+:\d+$")
_HOST_RE = re.compile(r"^host(\d+)$")
_STORAGE_DRIVERS = frozenset({"usb-storage", "uas"})


class DeviceResolutionError(ValueError):
    """Raised when a target device selector cannot be unambiguously resolved."""


@dataclass(slots=True, frozen=True)
class ResolvedTarget:
    """Result of resolving a user-supplied --dev selector."""

    device: StorageDevice
    target_lun: str | None = None


def _read_sysfs_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_sysfs_int(path: Path) -> int | None:
    text = _read_sysfs_text(path)
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _read_driver_name(iface_dir: Path) -> str:
    driver_link = iface_dir / "driver"
    try:
        if driver_link.is_symlink():
            return driver_link.resolve().name
    except OSError:
        return ""
    return ""


def _detect_protocol(driver: str, iface_protocol: str) -> TransportProtocol:
    proto_norm = iface_protocol.lower().zfill(2) if iface_protocol else ""
    if driver == "uas" or proto_norm == "62":
        return "UASP"
    if driver == "usb-storage" or proto_norm == "50":
        return "BOT"
    return "UNKNOWN"


def _scan_scsi_host(
    iface_dir: Path,
) -> tuple[int | None, list[str], list[str], list[str], dict[str, str]]:
    """Find scsi host<N>, LUN IDs, /dev/sdX, /dev/sgX, and node->LUN map."""
    scsi_host: int | None = None
    lun_entries: list[tuple[str, str | None, str | None]] = []

    try:
        children = sorted(iface_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return None, [], [], [], {}

    for child in children:
        host_match = _HOST_RE.match(child.name)
        if not host_match or not child.is_dir():
            continue
        scsi_host = int(host_match.group(1))
        for target_dir in sorted(child.glob("target*"), key=lambda p: p.name):
            if not target_dir.is_dir():
                continue
            for lun_dir in sorted(target_dir.iterdir(), key=lambda p: p.name):
                if not lun_dir.is_dir() or not _LUN_RE.match(lun_dir.name):
                    continue
                sd_name = _first_child_name(lun_dir / "block")
                sg_name = _first_child_name(lun_dir / "scsi_generic")
                lun_entries.append(
                    (
                        lun_dir.name,
                        f"/dev/{sd_name}" if sd_name else None,
                        f"/dev/{sg_name}" if sg_name else None,
                    )
                )
        break

    lun_entries.sort(key=lambda item: tuple(int(x) for x in item[0].split(":")))
    scsi_luns = [item[0] for item in lun_entries]
    sd_nodes: list[str] = []
    sg_nodes: list[str] = []
    node_to_lun: dict[str, str] = {}
    for lun_id, sd_node, sg_node in lun_entries:
        if sd_node is not None:
            sd_nodes.append(sd_node)
            node_to_lun[sd_node] = lun_id
        if sg_node is not None:
            sg_nodes.append(sg_node)
            node_to_lun[sg_node] = lun_id
    return scsi_host, scsi_luns, sd_nodes, sg_nodes, node_to_lun


def _first_child_name(directory: Path) -> str | None:
    if not directory.is_dir():
        return None
    try:
        names = sorted(p.name for p in directory.iterdir())
    except OSError:
        return None
    return names[0] if names else None


def scan_storage_devices(sysfs_root: Path = Path("/sys")) -> list[StorageDevice]:
    """Scan /sys/bus/usb/devices for USB Mass Storage devices and map SCSI nodes."""
    usb_devices_dir = sysfs_root / "bus" / "usb" / "devices"
    if not usb_devices_dir.is_dir():
        return []

    found: list[StorageDevice] = []
    try:
        entries = sorted(usb_devices_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for dev_dir in entries:
        port_path = dev_dir.name
        # Skip interface symlinks (e.g., 1-2:1.0) and root hubs (usb1)
        if ":" in port_path or port_path.startswith("usb"):
            continue
        if not dev_dir.is_dir():
            continue

        vid = _read_sysfs_text(dev_dir / "idVendor").lower()
        pid = _read_sysfs_text(dev_dir / "idProduct").lower()
        bus = _read_sysfs_int(dev_dir / "busnum")
        addr = _read_sysfs_int(dev_dir / "devnum")
        if not vid or not pid or bus is None or addr is None:
            continue

        storage_iface: Path | None = None
        driver_name = ""
        iface_subclass = ""
        iface_protocol = ""

        try:
            ifaces = sorted(dev_dir.glob(f"{port_path}:*"), key=lambda p: p.name)
        except OSError:
            ifaces = []

        for iface_dir in ifaces:
            if not iface_dir.is_dir():
                continue
            iface_class = _read_sysfs_text(iface_dir / "bInterfaceClass").lower().zfill(2)
            drv = _read_driver_name(iface_dir)
            if iface_class == "08" or drv in _STORAGE_DRIVERS:
                storage_iface = iface_dir
                driver_name = drv
                iface_subclass = _read_sysfs_text(iface_dir / "bInterfaceSubClass").lower().zfill(2)
                iface_protocol = _read_sysfs_text(iface_dir / "bInterfaceProtocol").lower().zfill(2)
                break

        if storage_iface is None:
            continue

        scsi_host, scsi_luns, sd_nodes, sg_nodes, node_to_lun = _scan_scsi_host(storage_iface)
        found.append(
            StorageDevice(
                vid=vid,
                pid=pid,
                bus=bus,
                addr=addr,
                port_path=port_path,
                usb_speed=_read_sysfs_text(dev_dir / "speed"),
                manufacturer=_read_sysfs_text(dev_dir / "manufacturer"),
                product=_read_sysfs_text(dev_dir / "product"),
                serial=_read_sysfs_text(dev_dir / "serial"),
                interface_subclass=iface_subclass,
                interface_protocol=iface_protocol,
                driver=driver_name,
                protocol=_detect_protocol(driver_name, iface_protocol),
                scsi_host=scsi_host,
                scsi_luns=scsi_luns,
                sd_nodes=sd_nodes,
                sg_nodes=sg_nodes,
                node_to_lun=node_to_lun,
            )
        )

    found.sort(key=lambda d: (d.bus, d.addr, d.port_path))
    return found


def resolve_device_selector(
    selector: str,
    devices: list[StorageDevice],
) -> ResolvedTarget:
    """Resolve a target selector ('1.12', '/dev/sda', '/dev/sg0', 'VID:PID').

    Raises DeviceResolutionError if no match or if VID:PID matches multiple devices.
    """
    raw = selector.strip()
    if not raw:
        raise DeviceResolutionError("Device selector must not be empty.")

    # 1. Exact Bus.Addr (e.g., "1.12")
    for dev in devices:
        if dev.dev_id == raw:
            return ResolvedTarget(device=dev, target_lun=None)

    # 2. Block or SCSI generic node ("/dev/sda", "sda", "/dev/sg0", "sg0")
    normalized_node = raw if raw.startswith("/dev/") else f"/dev/{raw}"
    for dev in devices:
        if normalized_node in dev.node_to_lun:
            return ResolvedTarget(device=dev, target_lun=dev.node_to_lun[normalized_node])
        if normalized_node in dev.sd_nodes:
            idx = dev.sd_nodes.index(normalized_node)
            lun = dev.scsi_luns[idx] if idx < len(dev.scsi_luns) else None
            return ResolvedTarget(device=dev, target_lun=lun)
        if normalized_node in dev.sg_nodes:
            idx = dev.sg_nodes.index(normalized_node)
            lun = dev.scsi_luns[idx] if idx < len(dev.scsi_luns) else None
            return ResolvedTarget(device=dev, target_lun=lun)

    # 3. VID:PID (case-insensitive) — fail-fast on duplicates
    lower = raw.lower()
    if ":" in lower:
        matches = [dev for dev in devices if dev.vid_pid.lower() == lower]
        if len(matches) == 1:
            return ResolvedTarget(device=matches[0], target_lun=None)
        if len(matches) > 1:
            candidates = "; ".join(
                f"{m.dev_id} (serial={m.serial or 'N/A'}, sd={','.join(m.sd_nodes) or '-'})"
                for m in matches
            )
            raise DeviceResolutionError(
                f"Ambiguous VID:PID '{raw}' matched {len(matches)} devices: {candidates}. "
                "Specify Bus.Addr or /dev/sdX instead."
            )

    raise DeviceResolutionError(
        f"Target device '{raw}' not found. "
        "Run 'uscap list' to see connected USB Mass Storage devices."
    )
