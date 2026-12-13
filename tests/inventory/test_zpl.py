import re

import pytest

from app.inventory import zpl

from app.inventory.zpl import MAX_CODE_LENGTH, LabelSpec, render_batch, render_label

SERIAL_22 = "PF3XK9R2MJ0K8LQ3N7Y2AB"


def _value_height(zpl, value):
    return int(re.search(rf"\^A0R,(\d+),\d+\^FB\d+,1,0,R\^FD{re.escape(value)}\^FS", zpl).group(1))


def test_label_is_3_wide_by_2_tall_on_a_2_in_roll():
    z = render_label(LabelSpec("FEST00001", (("Type", "Laptop"),), "Return to MAGFest FestOps"), 300)
    assert "^PW600" in z and "^LL900" in z
    assert "^PW406" in render_label(LabelSpec("U-00001", (), None), 203)
    assert "^LL609" in render_label(LabelSpec("U-00001", (), None), 203)
    assert "^BY3," in z and "^BY2," in render_label(LabelSpec("U-00001", (), None), 203)


def test_the_fullest_label_stays_inside_the_printable_area():
    spec = LabelSpec("R-00038", (("Type", "Laptop"), ("Details", "55 in, 4k, HDMI"),
                                 ("Vendor tag", "Vendor A: A0038"),
                                 ("Serial", SERIAL_22), ("Printed", "2026-11-07")),
                     "Rented asset. Return to MAGFest FestOps", "MAG-PNTR-007")
    for dpi, pw, ll in ((300, 600, 900), (203, 406, 609)):
        for line in render_label(spec, dpi).splitlines():
            origin = re.match(r"\^FO(\d+),(\d+)", line)
            if not origin:
                continue
            x, y = int(origin.group(1)), int(origin.group(2))
            assert 0 <= x < pw and 0 <= y < ll, line


def test_the_barcode_is_centred_along_the_length():
    z = render_label(LabelSpec("R-00038", (), None), 300)
    y = int(re.search(r"\^FO\d+,(\d+)\^BY", z).group(1))
    assert y == (900 - (11 * 7 + 35) * 3) // 2


def test_a_22_character_serial_prints_whole_at_the_normal_size():
    z = render_label(LabelSpec("R-00038", (("Serial", SERIAL_22),), None), 300)
    assert "^FD" + SERIAL_22 + "^FS" in z
    assert _value_height(z, SERIAL_22) == 45


@pytest.mark.parametrize("dpi", [300, 203])
def test_a_longer_serial_is_smaller_and_never_cut(dpi):
    long_serial = "PF3XK9R2MJ0K8LQ3N7Y2ABCDEFGH12"
    assert len(long_serial) == 30
    normal = render_label(LabelSpec("R-00038", (("Serial", SERIAL_22),), None), dpi)
    long = render_label(LabelSpec("R-00038", (("Serial", long_serial),), None), dpi)
    assert "^FD" + long_serial + "^FS" in long
    assert _value_height(long, long_serial) < _value_height(normal, SERIAL_22)


@pytest.mark.parametrize("dpi", [203, 300])
def test_rented_footer_prints_on_one_line(dpi):
    footer = "Rented asset. Return to MAGFest FestOps"
    zpl_text = render_label(LabelSpec("R-00038", (("Item", "Laptop"),), footer), dpi)
    assert zpl_text.count(f"^FD{footer}^FS") == 1
    assert ",1,0,C^FDRented asset" in zpl_text


def test_a_row_without_a_footer_prints_no_rule():
    assert "^GB" not in render_label(LabelSpec("C-0001", (("Kind", "Pallet"),), None), 300)
    assert "^GB" in render_label(LabelSpec("U-00001", (), "Return"), 300)


def test_caret_and_tilde_in_names_cannot_break_the_label():
    zpl = render_label(LabelSpec("C-0001", (("Name", "Bin ^XZ~JR"),), "Foot ^XZ"), 300)
    assert zpl.count("^XA") == 1 and zpl.count("^XZ") == 1
    assert "~JR" not in zpl


def test_unsupported_dpi_and_size_are_refused_and_batches_join():
    spec = LabelSpec("C-0001", (), None)
    with pytest.raises(ValueError):
        render_label(spec, 600)
    with pytest.raises(ValueError):
        render_label(spec, 300, 2.25, 1.25)
    assert render_batch([spec, LabelSpec("C-0002", (), None)], 300).count("^XA") == 2


@pytest.mark.parametrize("dpi,pw,ll,tile_w,tile_h", [(300, 1200, 1800, 600, 900),
                                                      (203, 812, 1218, 406, 609)])
def test_a_4x6_sheet_holds_the_label_four_times(dpi, pw, ll, tile_w, tile_h):
    spec = LabelSpec("C-0001", (("Kind", "Box"),), None)
    one = render_label(spec, dpi)
    sheet = render_label(spec, dpi, 4.0, 6.0)
    assert sheet.count("^XA") == 1 and f"^PW{pw}" in sheet and f"^LL{ll}" in sheet
    homes = re.findall(r"\^LH(\d+),(\d+)", sheet)
    assert homes == [("0", "0"), (str(tile_w), "0"), ("0", str(tile_h)),
                     (str(tile_w), str(tile_h))]
    assert sheet.count("^FDC-0001^FS") == 4 * one.count("^FDC-0001^FS")


@pytest.mark.parametrize("code", ["", "C-" + "1" * 19, "A>5B", "A^B", "A~B", "CAFÉ-1"])
def test_codes_the_barcode_would_change_are_refused(code):
    with pytest.raises(ValueError):
        render_label(LabelSpec(code, (), None), 300)


def test_a_twenty_character_code_prints_unchanged_and_twenty_one_is_refused():
    code = "C-" + "1" * 18
    assert len(code) == MAX_CODE_LENGTH
    for dpi in (300, 203):
        assert "^FD" + code + "^FS" in render_label(LabelSpec(code, (), None), dpi)
    with pytest.raises(ValueError):
        render_label(LabelSpec(code + "1", (), None), 300)


def test_line_breaks_in_names_become_spaces():
    zpl = render_label(LabelSpec("C-0001", (("Name", "Bin\nA"),), None), 300)
    assert "^FDBin A^FS" in zpl


def _heights(zpl):
    return [int(m) for m in re.findall(r"\^A0R,(\d+),\d+", zpl)]


def test_title_prints_large_between_number_and_rows():
    z = render_label(LabelSpec("R-00038", (("Type", "Laptop"),), None, "MAG-PNTR-007"), 300)
    title = re.search(r"\^FO(\d+),\d+\^A0R,(\d+),\d+\^FB\d+,1,0,C\^FDMAG-PNTR-007\^FS", z)
    assert title and int(title.group(2)) > 45
    number = re.search(r"\^FO(\d+),\d+\^A0R,\d+,\d+\^FB\d+,1,0,C\^FDR-00038\^FS", z)
    row = re.search(r"\^FO(\d+),\d+\^A0R,45,45\^FDType\^FS", z)
    assert int(number.group(1)) > int(title.group(1)) > int(row.group(1))


def test_label_without_title_renders_as_before():
    z = render_label(LabelSpec("U-00001", (("Type", "Laptop"),), "Return"), 300)
    assert z == "\n".join([
        "^XA", "^CI28", "^PW600", "^LL900", "^LH0,0",
        "^FO471,282^BY3,3,99^BCR,99,N,N,N^FDU-00001^FS",
        "^FO396,30^A0R,60,60^FB840,1,0,C^FDU-00001^FS",
        "^FO336,30^A0R,45,45^FDType^FS",
        "^FO336,30^A0R,45,45^FB840,1,0,R^FDLaptop^FS",
        "^FO81,30^GB6,840,6^FS",
        "^FO30,30^A0R,36,36^FB840,1,0,C^FDReturn^FS",
        "^XZ"])


def test_a_22_character_serial_still_prints_whole_with_a_title_and_details():
    z = render_label(LabelSpec("R-00038", (("Details", "55 in, 4k"), ("Serial", SERIAL_22)),
                               "Return", "MAG-PNTR-007"), 300)
    assert "^FD" + SERIAL_22 + "^FS" in z
    assert _value_height(z, SERIAL_22) == 45


def test_a_long_title_is_smaller_and_never_overprints():
    z = render_label(LabelSpec("R-00038", (), None, "A" * 40), 300)
    assert min(_heights(z)) < 66


# Top of the footer rule in inches, from the layout constants.
RULE_TOP = 2.0 - zpl._MARGIN - zpl._FOOTER_H - zpl._GAP - zpl._RULE_H


def test_rows_that_would_cross_the_footer_rule_are_dropped_from_the_end():
    rows = tuple((f"L{i}", f"V{i}") for i in range(8))
    titled = render_label(LabelSpec("R-00038", rows, "Return", "Name"), 300)
    assert "^FDL2^FS" in titled and "^FDL3^FS" not in titled
    no_footer = render_label(LabelSpec("R-00038", rows, None, "Name"), 300)
    assert "^FDL3^FS" in no_footer and "^FDL4^FS" not in no_footer
    for line in titled.splitlines():
        if line.startswith("^FO") and "^GB" not in line:
            x = int(re.match(r"\^FO(\d+)", line).group(1))
            assert x >= 600 - round(RULE_TOP * 300) or "Return" in line


def test_titled_label_keeps_serial_and_printed_and_drops_type_then_vendor_tag():
    rows = (("Type", "Laptop"), ("Vendor tag", "Vendor A: A0038"),
            ("Serial", SERIAL_22), ("Printed", "2026-11-07"))
    z = render_label(LabelSpec("R-00038", rows, "Return", "MAG-TV-009"), 300)
    assert "^FDType^FS" not in z and "^FDVendor tag^FS" in z
    assert "^FDSerial^FS" in z and "^FDPrinted^FS" in z
    assert _value_height(z, SERIAL_22) == 45
    five = rows + (("Extra", "x"),)
    z = render_label(LabelSpec("R-00038", five, "Return", "MAG-TV-009"), 300)
    assert "^FDVendor tag^FS" not in z and "^FDSerial^FS" in z and "^FDPrinted^FS" in z


def test_titled_label_drops_item_row_first_like_type():
    rows = (("Item", "Laptop"), ("Vendor tag", "Vendor A: A0038"),
            ("Serial", SERIAL_22), ("Printed", "2026-11-07"))
    z = render_label(LabelSpec("R-00038", rows, "Return", "MAG-TV-009"), 300)
    assert "^FDItem^FS" not in z and "^FDVendor tag^FS" in z


SPEC = "Laser Printer (BW, USB, DUPLEX)"
DATE = "2026/11/07"


def _just(z, text, align):
    m = re.search(rf"\^FO(\d+),(\d+)\^A0R,(\d+),\d+\^FB(\d+),1,0,{align}"
                  rf"\^FD{re.escape(text)}\^FS", z)
    return m and tuple(int(g) for g in m.groups())


def _no_field_crosses_the_rule(z):
    rule_x = int(re.search(r"\^FO(\d+),\d+\^GB", z).group(1))
    for line in z.splitlines():
        m = re.match(r"\^FO(\d+),\d+\^A0R,(\d+)", line)
        if m and "Return" not in line:
            assert int(m.group(1)) > rule_x, line


@pytest.mark.parametrize("dpi", [203, 300])
def test_spec_and_date_share_the_last_line_and_the_spec_fits_whole(dpi):
    rows = (("Model", "MFC-L2820DW"), ("Serial", "PF04CKVR"))
    z = render_label(LabelSpec("U-00001", rows, "Return", "MAG-PNTR-007", SPEC, DATE), dpi)
    span = round(3.0 * dpi) - 2 * round(0.1 * dpi)
    date_x, date_y, date_h, date_w = _just(z, DATE, "R")
    spec_x, spec_y, spec_h, spec_w = _just(z, SPEC, "L")
    assert date_h == round(zpl._ROW_H * dpi) and date_w == span
    assert spec_x == date_x and spec_y == date_y == round(0.1 * dpi)
    assert round(zpl._FOOTER_H * dpi) <= spec_h <= date_h
    assert spec_w + len(DATE) * 0.5 * date_h + round(zpl._GAP * dpi) <= span + 1
    serial = re.search(r"\^FO(\d+),\d+\^A0R,\d+,\d+\^FDSerial\^FS", z)
    assert date_x < int(serial.group(1))
    assert "|" not in z
    _no_field_crosses_the_rule(z)


@pytest.mark.parametrize("dpi", [203, 300])
def test_a_long_spec_is_cut_at_the_floor_and_the_date_stays_whole(dpi):
    long = "Laser Printer (" + "X" * 54 + ")"
    assert len(long) == 70
    z = render_label(LabelSpec("U-00001", (("Serial", "SN1"),), "Return", "T", long, DATE), dpi)
    assert _just(z, DATE, "R")[2] == round(zpl._ROW_H * dpi)
    spec = re.search(r"\^A0R,(\d+),\d+\^FB\d+,1,0,L\^FD([^^]*)\^FS", z)
    assert int(spec.group(1)) == round(zpl._FOOTER_H * dpi)
    assert long.startswith(spec.group(2)) and 0 < len(spec.group(2)) < 70
    _no_field_crosses_the_rule(z)


def test_a_short_spec_prints_at_row_height():
    z = render_label(LabelSpec("U-00001", (), None, "T", "Laminator", DATE), 300)
    assert _just(z, "Laminator", "L")[2] == 45


def test_titled_label_with_a_last_line_drops_model_then_vendor_tag():
    rows = (("Model", "MFC-L2820DW"), ("Vendor tag", "Vendor A: A0038"), ("Serial", "SN1"))
    z = render_label(LabelSpec("R-00038", rows, "Return", "MAG-PNTR-007", SPEC, DATE), 300)
    assert "^FDModel^FS" not in z and "^FDVendor tag^FS" in z
    assert "^FDSerial^FS" in z and _just(z, SPEC, "L") and _just(z, DATE, "R")
    more = (("Extra", "x"),) + rows
    z = render_label(LabelSpec("R-00038", more, "Return", "MAG-PNTR-007", SPEC, DATE), 300)
    assert "^FDVendor tag^FS" not in z and "^FDSerial^FS" in z and _just(z, DATE, "R")
    _no_field_crosses_the_rule(z)


def test_a_long_item_title_wraps_at_full_height():
    name = "Sharpie Fine Point Marker Black"
    z = render_label(LabelSpec("I-0001", (), None, name, title_lines=3), 300)
    assert re.search(rf"\^A0R,66,66\^FB840,3,0,C\^FD{name}\^FS", z)


def test_a_one_line_title_is_unchanged():
    z = render_label(LabelSpec("U-00001", (), None, "MAG-PNTR-007"), 300)
    assert "^FB840,1,0,C^FDMAG-PNTR-007^FS" in z


FULLEST = LabelSpec("R-00038", (("Model", "OptiPlex 7010"), ("Vendor tag", "Vendor A: A0038"),
                                ("Serial", SERIAL_22)),
                    "Rented asset. Return to MAGFest FestOps", "Signage PC 14",
                    "Signage PC (i5, 16GB)", "2026/12/13")


@pytest.mark.parametrize("dpi,pw,ll", [(300, 1200, 600), (203, 812, 406)])
def test_a_4x2_label_prints_upright_4_wide_by_2_tall(dpi, pw, ll):
    z = render_label(FULLEST, dpi, 4.0, 2.0)
    assert f"^PW{pw}" in z and f"^LL{ll}" in z
    assert "^BCN," in z and "^A0N," in z and "R," not in re.sub(r"\^FD[^^]*", "", z)
    for line in z.splitlines():
        origin = re.match(r"\^FO(\d+),(\d+)", line)
        if origin:
            assert 0 <= int(origin.group(1)) < pw and 0 <= int(origin.group(2)) < ll, line


def test_a_4x2_barcode_is_centred_across_the_width_with_unchanged_bars():
    z = render_label(LabelSpec("R-00038", (), None), 300, 4.0, 2.0)
    x = int(re.search(r"\^FO(\d+),\d+\^BY3,", z).group(1))
    assert x == (1200 - (11 * 7 + 35) * 3) // 2


def test_a_4x2_label_keeps_the_2x3_bands_in_the_same_order():
    tops = [int(y) for y in re.findall(r"\^FO\d+,(\d+)", render_label(FULLEST, 300, 4.0, 2.0))]
    assert tops == sorted(tops)
    for text in ("^FDR-00038^FS", "^FDSignage PC 14^FS", "^FD" + SERIAL_22 + "^FS",
                 "^FD2026/12/13^FS", "^FDRented asset. Return to MAGFest FestOps^FS"):
        assert text in render_label(FULLEST, 300, 4.0, 2.0)


def test_a_4x2_row_holds_29_characters_at_full_size_where_2x3_holds_22():
    serial_29, serial_30 = "A" * 29, "A" * 30
    wide = render_label(LabelSpec("R-00038", (("Serial", serial_29),), None), 300, 4.0, 2.0)
    assert re.search(rf"\^A0N,45,45\^FB1140,1,0,R\^FD{serial_29}\^FS", wide)
    longer = render_label(LabelSpec("R-00038", (("Serial", serial_30),), None), 300, 4.0, 2.0)
    assert not re.search(rf"\^A0N,45,45\^FB1140,1,0,R\^FD{serial_30}\^FS", longer)
    narrow = render_label(LabelSpec("R-00038", (("Serial", serial_29),), None), 300)
    assert _value_height(narrow, serial_29) < 45


def test_a_4x2_rule_runs_across_the_label():
    z = render_label(FULLEST, 300, 4.0, 2.0)
    assert "^GB1140,6,6^FS" in z


def test_a_4x6_sheet_still_tiles_the_2x3_label_not_the_4x2():
    sheet = render_label(LabelSpec("C-0001", (), None), 300, 4.0, 6.0)
    assert "^BCR," in sheet and "^BCN," not in sheet
