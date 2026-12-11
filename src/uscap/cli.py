"""CLI entrypoint for uscap."""

from __future__ import annotations

import json

import typer
from rich.console import Console
from rich.table import Table

from uscap.device import scan_storage_devices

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
