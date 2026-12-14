"""Aligned Bus Hound-style table formatter, Hex+ASCII dump, and JSONL serializer."""

from __future__ import annotations

import json
from collections.abc import Iterable

from rich.text import Text

from uscap.models import Phase, UnifiedPacket


def format_hex_grouped(
    raw_hex: str,
    *,
    max_bytes: int = 16,
    full_len: int | None = None,
) -> str:
    """Group space-separated hex bytes in 4-byte blocks with '...' on truncation."""
    if not raw_hex:
        return ""
    parts = raw_hex.split(None, max_bytes + 1)
    if not parts:
        return ""

    truncated = False
    if len(parts) > max_bytes:
        tokens = [t.lower() for t in parts[:max_bytes]]
        truncated = True
    else:
        tokens = [t.lower() for t in parts]
        if full_len is not None and full_len > len(tokens):
            truncated = True

    groups = [" ".join(tokens[i : i + 4]) for i in range(0, len(tokens), 4)]
    out = "  ".join(groups)
    return f"{out} ..." if truncated else out


_ASCII_TRANS = bytes(b if 32 <= b <= 126 else ord(".") for b in range(256))


def format_hex_ascii_dump(
    raw_hex: str,
    *,
    width: int = 16,
    max_bytes: int | None = None,
) -> str:
    """Render an offset + hex + printable ASCII dump for TUI and CLI inspection."""
    if not raw_hex or not raw_hex.strip():
        return "(no payload bytes)"

    if max_bytes is not None:
        if max_bytes <= 0:
            return "(no payload bytes)"
        parts = raw_hex.split(None, max_bytes)
        hex_source = " ".join(parts[:max_bytes])
    else:
        hex_source = raw_hex

    raw_bytes = bytes.fromhex(hex_source)
    if not raw_bytes:
        return "(no payload bytes)"

    n_bytes = len(raw_bytes)
    offset_width = 6 if n_bytes > 0x10000 else 4
    max_hex_width = width * 3 - 1 + max(0, (width - 1) // 4)
    ascii_all = raw_bytes.translate(_ASCII_TRANS).decode("ascii")
    lines: list[str] = []

    if width == 16:
        for offset in range(0, n_bytes, 16):
            chunk = raw_bytes[offset : offset + 16]
            h = chunk.hex(" ")
            c_len = len(chunk)
            if c_len == 16:
                hex_str = f"{h[:11]}  {h[12:23]}  {h[24:35]}  {h[36:]}"
            elif c_len > 12:
                hex_str = f"{h[:11]}  {h[12:23]}  {h[24:35]}  {h[36:]}"
            elif c_len > 8:
                hex_str = f"{h[:11]}  {h[12:23]}  {h[24:]}"
            elif c_len > 4:
                hex_str = f"{h[:11]}  {h[12:]}"
            else:
                hex_str = h
            ascii_str = ascii_all[offset : offset + c_len]
            lines.append(f"{offset:0{offset_width}x}:  {hex_str:<{max_hex_width}}  |{ascii_str}|")
    else:
        for offset in range(0, n_bytes, width):
            chunk = raw_bytes[offset : offset + width]
            hex_parts: list[str] = []
            for idx, b in enumerate(chunk):
                if idx > 0 and idx % 4 == 0:
                    hex_parts.append("")
                hex_parts.append(f"{b:02x}")
            hex_str = " ".join(hex_parts)
            ascii_str = ascii_all[offset : offset + len(chunk)]
            lines.append(f"{offset:0{offset_width}x}:  {hex_str:<{max_hex_width}}  |{ascii_str}|")
    return "\n".join(lines)


class TableFormatter:
    """Bus Hound-inspired aligned plain-text and Rich-styled packet table formatter."""

    def __init__(
        self,
        *,
        wide: bool = False,
        data_max_bytes: int = 16,
        data_width: int = 52,
        desc_width: int = 34,
    ) -> None:
        self.wide = wide
        self.data_max_bytes = data_max_bytes
        self.data_width = data_width
        self.desc_width = desc_width

    def header_lines(self) -> tuple[str, str]:
        if self.wide:
            hdr = (
                f"{'Device':>7}  {'Phase':<5}  {'EP':<7}  {'Tag':>6}  "
                f"{'Data':<{self.data_width}}  {'Description':<{self.desc_width}}  "
                f"{'Time(us)':>12}  {'Delta(us)':>10}"
            )
            sep = (
                f"{'-' * 7}  {'-' * 5}  {'-' * 7}  {'-' * 6}  "
                f"{'-' * self.data_width}  {'-' * self.desc_width}  "
                f"{'-' * 12}  {'-' * 10}"
            )
            return hdr, sep

        hdr = (
            f"{'Device':>7}  {'Phase':<5}  "
            f"{'Data':<{self.data_width}}  {'Description':<{self.desc_width}}  "
            f"{'Time(us)':>12}  {'Delta(us)':>10}"
        )
        sep = (
            f"{'-' * 7}  {'-' * 5}  "
            f"{'-' * self.data_width}  {'-' * self.desc_width}  "
            f"{'-' * 12}  {'-' * 10}"
        )
        return hdr, sep

    def format_row(self, pkt: UnifiedPacket) -> str:
        data_col = format_hex_grouped(
            pkt.raw_hex,
            max_bytes=self.data_max_bytes,
            full_len=pkt.full_len,
        )
        if len(data_col) > self.data_width:
            data_col = f"{data_col[: self.data_width - 3]}..."

        desc_col = pkt.desc
        if len(desc_col) > self.desc_width:
            desc_col = f"{desc_col[: self.desc_width - 3]}..."

        time_str = f"{pkt.rel_us:12.3f}"
        delta_str = f"{pkt.delta_us:10.3f}"

        if self.wide:
            ep_str = pkt.ep or "-"
            tag_str = str(pkt.tag) if pkt.tag is not None else "-"
            return (
                f"{pkt.dev:>7}  {pkt.phase.value:<5}  {ep_str:<7}  {tag_str:>6}  "
                f"{data_col:<{self.data_width}}  {desc_col:<{self.desc_width}}  "
                f"{time_str}  {delta_str}"
            )

        return (
            f"{pkt.dev:>7}  {pkt.phase.value:<5}  "
            f"{data_col:<{self.data_width}}  {desc_col:<{self.desc_width}}  "
            f"{time_str}  {delta_str}"
        )

    def format_rich_row(self, pkt: UnifiedPacket) -> Text:
        """Return a Rich Text line styled by error/status semantics."""
        line = self.format_row(pkt)
        if pkt.is_error:
            return Text(line, style="bold red")
        if pkt.phase is Phase.OK:
            return Text(line, style="green")
        if pkt.phase is Phase.CDB:
            return Text(line, style="cyan")
        if pkt.phase is Phase.CTL:
            return Text(line, style="magenta")
        if pkt.phase is Phase.PNP:
            return Text(line, style="bold yellow")
        return Text(line)

    def format_table(self, packets: Iterable[UnifiedPacket]) -> str:
        hdr, sep = self.header_lines()
        lines = [hdr, sep]
        for pkt in packets:
            lines.append(self.format_row(pkt))
        return "\n".join(lines)


class JsonlFormatter:
    """Compact one-line-per-packet JSONL serializer/deserializer."""

    def format_packet(self, pkt: UnifiedPacket) -> str:
        return json.dumps(pkt.to_dict(), separators=(",", ":"), ensure_ascii=False)

    def parse_line(self, line: str) -> UnifiedPacket:
        obj = json.loads(line)
        return UnifiedPacket.from_dict(obj)
