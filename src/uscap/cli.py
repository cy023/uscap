"""CLI entrypoint for uscap."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from uscap.capture import CaptureConfig, CaptureError, CaptureSession
from uscap.device import scan_storage_devices
from uscap.formatter import JsonlFormatter, TableFormatter
from uscap.models import Phase, UnifiedPacket
from uscap.parser import auto_decode, decode_usb_errno, parse_hex_bytes
from uscap.setup_env import (
    SetupError,
    collect_status,
    setup_environment,
    teardown_environment,
)

app = typer.Typer(
    name="uscap",
    help="Dual-Layer USB + SCSI Packet Capture & Protocol Analyzer for Linux.",
    no_args_is_help=True,
)
console = Console()


@app.callback()
def main() -> None:
    """Dual-Layer USB + SCSI Packet Capture & Protocol Analyzer for Linux."""


@app.command("list")
def list_devices(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output connected USB Mass Storage devices as JSON.",
    ),
) -> None:
    """List connected USB Mass Storage devices and mapped /dev/sdX, /dev/sgX nodes."""
    devices = scan_storage_devices()
    if as_json:
        typer.echo(json.dumps([d.to_dict() for d in devices], indent=2))
        return

    if not devices:
        console.print("[yellow]No USB Mass Storage devices detected.[/yellow]")
        return

    table = Table(title="USB Mass Storage Devices", show_lines=False)
    table.add_column("Bus.Dev", style="cyan", no_wrap=True)
    table.add_column("VID:PID", style="magenta", no_wrap=True)
    table.add_column("Proto", style="green", no_wrap=True)
    table.add_column("Speed", no_wrap=True)
    table.add_column("Port", no_wrap=True)
    table.add_column("Host", no_wrap=True)
    table.add_column("sdX", style="bold", no_wrap=True)
    table.add_column("sgX", no_wrap=True)
    table.add_column("Product")

    for d in devices:
        speed = f"{d.usb_speed}M" if d.usb_speed else "-"
        host = f"host{d.scsi_host}" if d.scsi_host is not None else "-"
        sd_str = ", ".join(d.sd_nodes) if d.sd_nodes else "-"
        sg_str = ", ".join(d.sg_nodes) if d.sg_nodes else "-"
        label = " ".join(p for p in (d.manufacturer, d.product) if p) or "-"
        table.add_row(
            d.dev_id,
            d.vid_pid,
            d.protocol,
            speed,
            d.port_path,
            host,
            sd_str,
            sg_str,
            label,
        )

    console.print(table)


@app.command(
    "decode",
    context_settings={"ignore_unknown_options": True},
)
def decode_payload(
    payload: str = typer.Argument(
        ...,
        help="Hex payload (CDB/Sense/CBW/CSW/UASP/Setup) or negative errno with --type errno.",
    ),
    kind: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Force decoder type: cdb, sense, cbw, csw, uasp, setup, or errno.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output decoded result as JSON.",
    ),
) -> None:
    """Decode a raw hex CDB / Sense / CBW / CSW / UASP IU payload or USB errno offline."""
    norm_kind = kind.strip().lower() if kind else None
    raw_hex = ""

    if norm_kind == "errno":
        try:
            code = int(payload.strip(), 0)
        except ValueError as exc:
            console.print(f"[red]Invalid errno integer '{payload}': {exc}[/red]")
            raise typer.Exit(code=1) from exc
        info = decode_usb_errno(code)
    else:
        try:
            raw_bytes = parse_hex_bytes(payload)
        except ValueError as exc:
            console.print(f"[red]Invalid hex input: {exc}[/red]")
            raise typer.Exit(code=1) from exc
        raw_hex = raw_bytes.hex(" ")
        info = auto_decode(raw_bytes, hint=norm_kind)

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "kind": info.kind,
                    "summary": info.summary,
                    "is_error": info.is_error,
                    "tag": info.tag,
                    "raw_hex": raw_hex,
                    "details": info.details,
                },
                indent=2,
            )
        )
        return

    style = "bold red" if info.is_error else "bold green"
    console.print(f"[{style}][{info.kind}] {info.summary}[/{style}]")
    if raw_hex:
        console.print(f"[dim]Raw ({len(raw_hex.split())}B):[/dim] {raw_hex}")

    if info.details:
        detail_table = Table(show_header=True, box=None, pad_edge=False)
        detail_table.add_column("Field", style="cyan", no_wrap=True)
        detail_table.add_column("Value")
        for field_name, field_val in info.details.items():
            detail_table.add_row(field_name, field_val)
        console.print(detail_table)


def _parse_phases_option(phases_csv: str | None) -> set[Phase] | None:
    if not phases_csv:
        return None
    lookup = {p.value.lower(): p for p in Phase}
    selected: set[Phase] = set()
    for raw_tok in phases_csv.split(","):
        tok = raw_tok.strip()
        if not tok:
            continue
        matched = lookup.get(tok.lower())
        if matched is None:
            valid = ", ".join(p.value for p in Phase)
            raise typer.BadParameter(f"Unknown phase '{tok}'. Valid values: {valid}")
        selected.add(matched)
    return selected or None


@app.command("cap")
def capture_command(
    dev: str = typer.Option(
        ...,
        "--dev",
        "-d",
        help="Target USB Mass Storage device (Bus.Addr, /dev/sdX, /dev/sgX, or VID:PID). Required.",
    ),
    phases: str | None = typer.Option(
        None,
        "--phases",
        "-p",
        help="Comma-separated Phase filter (e.g. CDB,IN,OUT,SENSE,USTS,RESET).",
    ),
    fmt: str = typer.Option(
        "table",
        "--format",
        "-f",
        help="Output format: table or jsonl.",
    ),
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Write JSONL capture trace to file (created with 0600 permissions).",
        ),
    ] = None,
    duration: float | None = typer.Option(
        None,
        "--duration",
        help="Stop automatically after N seconds (default: run until Ctrl+C or PNP remove).",
    ),
    snaplen: int | None = typer.Option(
        None,
        "--snaplen",
        help=(
            "Optional max Bulk/Isoc data payload bytes to retain "
            "(default: full payload up to kernel usbmon ring cap; headers never truncated)."
        ),
    ),
    wide: bool = typer.Option(
        False,
        "--wide",
        help="Include EP and Tag columns in table output.",
    ),
    no_pnp: bool = typer.Option(
        False,
        "--no-pnp",
        help="Disable AF_NETLINK PNP hot-plug monitoring.",
    ),
) -> None:
    """Capture live dual-layer USB + SCSI traffic for a specific USB Mass Storage device."""
    norm_fmt = fmt.strip().lower()
    if norm_fmt not in ("table", "jsonl"):
        raise typer.BadParameter("Format must be 'table' or 'jsonl'.")

    phase_filter = _parse_phases_option(phases)
    cfg = CaptureConfig(
        dev=dev,
        phases=phase_filter,
        snaplen=snaplen,
        jsonl_path=output,
        enable_pnp=not no_pnp,
    )
    session = CaptureSession(cfg)
    table_fmt = TableFormatter(wide=wide)
    jsonl_fmt = JsonlFormatter()

    def _emit_packet(pkt: UnifiedPacket) -> None:
        if norm_fmt == "jsonl":
            typer.echo(jsonl_fmt.format_packet(pkt))
        else:
            console.print(table_fmt.format_rich_row(pkt))

    session.subscribe(_emit_packet)

    try:
        session.start()
    except CaptureError as exc:
        console.print(f"[bold red]Capture failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    if norm_fmt == "table":
        hdr, sep = table_fmt.header_lines()
        console.print(hdr, style="bold")
        console.print(sep, style="dim")

    try:
        if duration is not None and duration > 0:
            session.wait_until_stopped(timeout=duration)
        else:
            while session.is_running():
                time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    finally:
        stats = session.stop()

    if norm_fmt == "table":
        note = " (stopped: target PNP remove)" if stats.stopped_by_pnp_remove else ""
        console.print(
            f"\n[dim]Captured {stats.total_packets} packets "
            f"({stats.error_count} errors, {stats.dropped_packets} dropped) "
            f"in {stats.duration_ms:.1f} ms{note}[/dim]"
        )


@app.command("tui")
def tui_command(
    dev: str | None = typer.Option(
        None,
        "--dev",
        "-d",
        help="Optional initial USB Mass Storage device selector to pre-select in the TUI.",
    ),
    open_file: Annotated[
        Path | None,
        typer.Option(
            "--open",
            "-o",
            help="Open an existing .jsonl capture file for offline TUI replay (no root required).",
        ),
    ] = None,
    snaplen: int | None = typer.Option(
        None,
        "--snaplen",
        help=(
            "Optional max Bulk/Isoc data payload bytes to retain "
            "(default: full payload up to kernel usbmon ring cap; headers never truncated)."
        ),
    ),
) -> None:
    """Launch the interactive Textual terminal monitor (live capture or offline .jsonl replay)."""
    from uscap.tui import run_tui

    run_tui(dev=dev, snaplen=snaplen, open_path=open_file)


@app.command("mcp")
def mcp_command() -> None:
    """Start the FastMCP stdio server for AI coding agents."""
    from uscap.mcp_server import run_mcp_server

    run_mcp_server()


@app.command("setup")
def setup_command(
    user: str | None = typer.Option(
        None,
        "--user",
        "-u",
        help="Add specified user to the 'uscap' group (defaults to $SUDO_USER).",
    ),
    no_udev: bool = typer.Option(
        False,
        "--no-udev",
        help="Skip writing /etc/udev/rules.d/99-uscap.rules.",
    ),
    persist: bool = typer.Option(
        False,
        "--persist",
        help=(
            "Install /etc/modules-load.d/uscap.conf and a systemd oneshot unit "
            "so setup survives reboots."
        ),
    ),
    status: bool = typer.Option(
        False,
        "--status",
        help="Read-only diagnostic check (does not require root).",
    ),
    teardown: bool = typer.Option(
        False,
        "--teardown",
        help=(
            "Disable and remove the isolated tracefs instance "
            "and any installed boot persistence files."
        ),
    ),
) -> None:
    """Initialize kernel tracing (usbmon + isolated tracefs) and non-root permissions."""
    if status and teardown:
        console.print("[red]Cannot combine --status and --teardown.[/red]")
        raise typer.Exit(code=2)

    if status:
        console.print("[bold]=== uscap Environment Status ===[/bold]")
        checks = collect_status()
        style_map = {
            "OK": "green",
            "WARN": "yellow",
            "MISS": "bold red",
            "INFO": "dim",
        }
        has_miss = False
        for chk in checks:
            if chk.level == "MISS":
                has_miss = True
            st = style_map[chk.level]
            console.print(f"[{st}][{chk.level:<4}][/{st}] {chk.message}")
        if has_miss:
            raise typer.Exit(code=1)
        return

    try:
        if teardown:
            messages = teardown_environment()
        else:
            messages = setup_environment(
                user=user,
                install_udev=not no_udev,
                persist=persist,
            )
    except SetupError as exc:
        console.print(f"[bold red]Setup failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    for msg in messages:
        if msg.startswith("[OK]"):
            console.print(f"[green]{msg}[/green]")
        elif msg.startswith("[WARN]"):
            console.print(f"[yellow]{msg}[/yellow]")
        elif msg.startswith("[NOTE]"):
            console.print(f"[cyan]{msg}[/cyan]")
        else:
            console.print(f"[dim]{msg}[/dim]")
