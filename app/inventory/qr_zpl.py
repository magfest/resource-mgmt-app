"""Draw a label code's QR symbol as a ZPL ^GFA graphic.

The symbol is a bitmap made here, not the printer's ^BQ command, so it prints
the same on the 203 and 300 dpi Zebras. Codes use QR version 1 at error level H,
which holds a 4-character label code with room to spare. The bitmap carries no
quiet zone; the label layout keeps 4 modules clear around it.
"""
import segno


def module_dots(dpi: int, inches_per_module: float) -> int:
    """Return the printer dots for one QR module, never fewer than 2."""
    return max(2, round(dpi * inches_per_module))


def qr_graphic(code: str, module_dots: int) -> tuple[str, int]:
    """Return the ^GFA field for `code` and its width in dots.

    Raises:
        ValueError: The code does not fit QR version 1 at error level H.
    """
    # boost_error=False keeps level H; segno would otherwise raise it silently, so
    # every label prints the same symbol for the same code.
    symbol = segno.make_qr(code, version=1, error="h", boost_error=False)
    width = symbol.symbol_size(border=0)[0] * module_dots
    row_bytes = (width + 7) // 8
    rows = []
    for modules in symbol.matrix_iter(border=0):
        bits = "".join(("1" if dark else "0") * module_dots for dark in modules)
        bits = bits.ljust(row_bytes * 8, "0")
        row = int(bits, 2).to_bytes(row_bytes, "big").hex().upper()
        # ZPL ASCII compression: ":" repeats the previous row. Spelling every row out
        # made a 4x2 label about 28 KB and a 500-label batch page about 14 MB.
        rows.extend([row] + [":"] * (module_dots - 1))
    total = row_bytes * module_dots * symbol.symbol_size(border=0)[1]
    return f"^GFA,{total},{total},{row_bytes},{''.join(rows)}", width
