"""Word, Excel and PowerPoint attachments. The files are written here part by part, so that each test shows the XML it is about."""
import io
import zipfile

import pytest

from orchestrator import context_extract as cx
from orchestrator import office_text
from orchestrator.context_extract import ContextError

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
P = 'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"


def rels(**targets: str) -> str:
    """rId1="worksheet:worksheets/sheet1.xml" and so on."""
    return "<Relationships xmlns='http://schemas.openxmlformats.org/package/2006/relationships'>" + "".join(
        f'<Relationship Id="{i}" Type="{REL}{t.split(":", 1)[0]}" Target="{t.split(":", 1)[1]}"/>' for i, t in targets.items()) + "</Relationships>"


def package(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            z.writestr(name, body)
    return buffer.getvalue()


def word(body: str, **more: str) -> bytes:
    return package({"_rels/.rels": rels(rId1="officeDocument:word/document.xml"),
                    "word/document.xml": f"<w:document {W}><w:body>{body}</w:body></w:document>", **more})


def p(text: str, props: str = "") -> str:
    return f"<w:p>{f'<w:pPr>{props}</w:pPr>' if props else ''}<w:r><w:t>{text}</w:t></w:r></w:p>"


def excel(sheet: str, *, strings: str = "", styles: str = "", workbook: str = "", state: str = "") -> bytes:
    return package({
        "_rels/.rels": rels(rId1="officeDocument:xl/workbook.xml"),
        "xl/workbook.xml": f'<workbook {S}>{workbook}<sheets><sheet name="Costs" sheetId="1" {state} r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": rels(rId1="worksheet:worksheets/sheet1.xml", rId2="sharedStrings:sharedStrings.xml", rId3="styles:styles.xml"),
        "xl/worksheets/sheet1.xml": f"<worksheet {S}><sheetData>{sheet}</sheetData></worksheet>",
        "xl/sharedStrings.xml": f"<sst {S}>{strings}</sst>", "xl/styles.xml": f"<styleSheet {S}>{styles}</styleSheet>"})


def text_of(name: str, data: bytes) -> str:
    return cx.extract_file(name, data)[1]


def test_a_word_document_keeps_headings_lists_tables_and_notes():
    data = word(p("Lease", '<w:pStyle w:val="Heading1"/>') + p("Pay monthly.", '<w:tabs><w:tab w:val="left" w:pos="720"/></w:tabs>')
                + p("Keys", "<w:numPr/>")
                + f"<w:tbl><w:tr><w:tc>{p('')}</w:tc><w:tc>{p('Rent')}</w:tc></w:tr><w:tr><w:tc>{p('2027')}</w:tc><w:tc>{p('900')}{p('net')}</w:tc></w:tr></w:tbl>"
                + '<w:p><w:r><w:t>Deposit</w:t><w:footnoteReference w:id="2"/></w:r></w:p>',
                **{"word/_rels/document.xml.rels": rels(rId1="footnotes:footnotes.xml"),
                   "word/footnotes.xml": f'<w:footnotes {W}><w:footnote w:type="separator" w:id="0">{p("")}</w:footnote>'
                                         f'<w:footnote w:id="2">{p("Two months.")}</w:footnote></w:footnotes>'})
    assert text_of("lease.docx", data) == ("# Lease\nPay monthly.\n- Keys\n | Rent\n2027 | 900 net\nDeposit[note 2]\n\n[note 2] Two months.")


def test_deleted_text_of_tracked_changes_and_repeated_text_boxes_are_left_out():
    data = word('<w:p><w:ins><w:r><w:t>12 euros</w:t></w:r></w:ins><w:del><w:r><w:delText>10 euros</w:delText></w:r></w:del></w:p>'
                '<w:p><mc:AlternateContent xmlns:mc="urn:x"><mc:Choice><w:r><w:t>Box</w:t></w:r></mc:Choice>'
                '<mc:Fallback><w:r><w:t>Box</w:t></w:r></mc:Fallback></mc:AlternateContent></w:p>')
    assert text_of("offer.docx", data) == "12 euros\nBox"


def test_a_sheet_is_read_as_a_table_with_dates_and_readable_numbers():
    data = excel(
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>Paid</t></is></c></row>'
        '<row r="2"><c r="A2" s="1"><v>46380</v></c><c r="B2"><v>0.30000000000000004</v></c><c r="C2" t="b"><v>1</v></c></row>'
        '<row r="3"><c r="A3" s="2"><v>46380.5</v></c><c r="B3"><f>SUM(B1:B2)</f></c><c r="C3" s="3"><v>1.5</v></c></row>',
        strings="<si><r><t>Due </t></r><r><t>date</t></r><rPh><t>x</t></rPh></si>",
        styles='<numFmts><numFmt numFmtId="164" formatCode="dd/mm/yyyy hh:mm"/><numFmt numFmtId="165" formatCode="[h]:mm"/></numFmts>'
               '<cellStyleXfs><xf numFmtId="14"/></cellStyleXfs>'
               '<cellXfs><xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="164"/><xf numFmtId="165"/></cellXfs>')
    assert text_of("costs.xlsx", data) == (
        "## Sheet: Costs\nDue date |  | Paid\n2026-12-24 | 0.3 | TRUE\n2026-12-24 12:00 | =SUM(B1:B2) | 1.5")


def test_a_hidden_sheet_is_named_but_not_read():
    text = text_of("costs.xlsx", excel('<row><c t="str"><v>salaries</v></c></row>', state='state="hidden"'))
    assert text == '[The hidden sheet "Costs" is not included]'


def test_dates_count_from_1904_when_the_workbook_says_so():
    data = excel('<row><c s="1"><v>0.25</v></c><c s="1"><v>44918</v></c></row>', workbook='<workbookPr date1904="1"/>',
                 styles='<cellXfs><xf/><xf numFmtId="14"/></cellXfs>')
    assert text_of("mac.xlsx", data).endswith("06:00 | 2026-12-24")


def test_slides_come_in_the_order_they_are_shown():
    slide = lambda t: f"<p:sld {P}><a:p><a:r><a:t>{t}</a:t></a:r></a:p></p:sld>"
    data = package({"_rels/.rels": rels(rId1="officeDocument:ppt/presentation.xml"),
                    "ppt/presentation.xml": f'<p:presentation {P}><p:sldIdLst><p:sldId r:id="rId2" id="256"/><p:sldId id="257" r:id="rId1"/></p:sldIdLst></p:presentation>',
                    "ppt/_rels/presentation.xml.rels": rels(rId1="slide:slides/slide1.xml", rId2="slide:slides/slide2.xml"),
                    "ppt/slides/slide1.xml": slide("Second"), "ppt/slides/slide2.xml": slide("First"), "ppt/notesSlides/n.xml": "<a/>"})
    assert text_of("deck.pptx", data) == "## Slide 1\nFirst\n\n## Slide 2\nSecond\n\n[The speaker notes are not included]"


def test_a_workbook_with_nothing_in_it_is_refused():
    with pytest.raises(ContextError, match="has no text"):
        cx.extract_file("empty.xlsx", excel('<row r="1"><c r="D1" s="1"/></row>'))


def test_a_long_document_is_cut_and_says_so():
    _name, text, truncated = cx.extract_file("long.docx", word(p("word " * 1000) * 30))
    assert truncated and len(text) == cx.MAX_STORED_CHARS


def test_one_long_text_used_in_many_cells_does_not_fill_the_memory():
    cells = "".join(f'<c r="A{i}" t="s"><v>0</v></c>' for i in range(5000))
    data = excel(f"<row>{cells}</row>", strings=f"<si><t>{'x' * 50_000}</t></si>")
    parts = office_text.office_text(".xlsx", data, cx.MAX_STORED_CHARS)
    assert cx.MAX_STORED_CHARS < len(parts) < 2 * cx.MAX_STORED_CHARS  # the start of the row, and no more


@pytest.mark.parametrize("name,data,why", [
    ("a.docx", b"\xd0\xcf\x11\xe0 rest", "password-protected"),
    ("a.docx", b"not a zip", "could not read"),
    ("a.docx", package({"hello.txt": "x"}), "not a complete"),
    ("a.docx", word("<w:p>"), "could not read"),
    ("a.doc", b"\xd0\xcf\x11\xe0 rest", "save it as .docx or PDF"),
    ("a.docx", package({"_rels/.rels": rels(rId1="officeDocument:word/document.xml"),
                        "word/document.xml": '<!DOCTYPE a [<!ENTITY b "bbbbbbbbbb">]><a>&b;</a>'}), "document type"),
])
def test_broken_or_hostile_files_are_refused_with_a_reason(name, data, why):
    with pytest.raises(ContextError, match=why):
        cx.extract_file(name, data)


def test_a_small_file_that_unpacks_to_a_huge_one_is_refused(monkeypatch):
    monkeypatch.setattr(office_text, "MAX_XML_BYTES", 1_000_000)
    data = word("<w:p/>" * 500_000)
    assert len(data) < 50_000
    with pytest.raises(ContextError, match="too large once unpacked"):
        cx.extract_file("bomb.docx", data)


@pytest.mark.parametrize("data", ["name;price\nBrød;12".encode(e) for e in ("utf-8", "utf-8-sig", "utf-16", "cp1252")])
def test_text_is_read_in_the_encoding_it_was_saved_in(data):
    assert text_of("prices.csv", data) == "name;price\nBrød;12"


def test_one_damaged_character_does_not_change_how_the_rest_is_read():
    assert cx.decode_text("Brød, café, naïve".encode() + b"\xff") == "Brød, café, naïve\ufffd"
