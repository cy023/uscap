"""CLI entrypoint for uscap."""

from __future__ import annotations

import json

import typer
from rich.console import Console
from rich.table import Table

from uscap.device import scan_storage_devices
from uscap.parser import auto_decode, decode_usb_errno, parse_hex_bytes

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
        raw_hex = " ".join(f"{b:02x}" for b in raw_bytes)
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
