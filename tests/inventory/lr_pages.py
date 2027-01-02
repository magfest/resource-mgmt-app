"""Builds pages shaped like a saved LensRentals shipping manifest, with invented values."""
from __future__ import annotations


def box_row(number: int, tracking: str, carrier: str = "UPS", size: str = "16x14x25") -> str:
    link = (f'<a href="http://example.com/track?n={tracking}" target="_blank">'
            f'{carrier} - {tracking}</a>') if tracking else ""
    return (f'<tr class=" "><td style="padding-left: 5px;"><div style="display: flex;">'
            f'<i class="glyphicon glyphicon-chevron-right"></i><div><div><b>Box #{number} • {size}'
            f'</b></div><small class="visible-xs-block">{link}</small></div></div></td>'
            f'<td class="text-center hidden-xs">{link}</td>'
            f'<td class="text-center hidden-xs">01-02-2030 4:10 am</td><td></td></tr>')


def piece_row(name: str, number: str, level: int, padding: int | None = -1) -> str:
    """One piece. `name` is HTML, as on the page. `padding` replaces the level's indent."""
    indent = 35 + 30 * level if padding == -1 else padding
    style = "" if indent is None else f' style="padding-left: {indent}px;"'
    return (f'<tr class="hidden "><td{style}><div style="display: flex;"><div>&nbsp;</div>  <div>'
            f'<div>{name}</div><small class="visible-xs-block">{number}</small></div></div></td>'
            f'<td class="text-center hidden-xs">{number}</td><td class="hidden-xs"></td>'
            f'<td class="text-center"><button type="button">Receive</button></td></tr>')


def page(*rows: str, order: str = "1234567", whole: bool = True) -> str:
    body = (f'<h1>Shipping Manifest for Order #{order}</h1><div>Receiving Repacking</div>'
            f'<table class="table"><thead><tr class=""><th>Item</th><th>Tracking / Serial Number'
            f'</th><th>Delivered At</th><th>Received At</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')
    if not whole:
        return body
    return ('<!DOCTYPE html><html><head><title>Rent</title><script>var csrf = "secret-token";'
            '</script></head><body><a href="/account">someone@example.com</a>'
            f'{body}</body></html>')
