"""The text of a Word, Excel or PowerPoint file (the zipped XML formats), with the standard library only.

The file comes from outside, so it is read as untrusted: a document type declaration is refused (these formats never
have one, and it is how entity bombs are made), the amount of XML unpacked is limited however small the zip is, and
reading stops once there is more text than would be kept.
"""
from __future__ import annotations

import contextlib
import io
import posixpath
import re
import zipfile
import zlib
from collections.abc import Callable
from datetime import datetime, timedelta
from xml.parsers import expat

MAX_XML_BYTES = 40 * 1024 * 1024   # over all parts of one file
MAX_PADDING = 50                   # empty cells written out between two filled ones

WORD, EXCEL, POWERPOINT = (".docx", ".docm"), (".xlsx", ".xlsm"), (".pptx", ".pptm")
EXTENSIONS = frozenset({*WORD, *EXCEL, *POWERPOINT})


class OfficeError(ValueError):
    """Why the file cannot be read, written for the person who attached it."""


class _Enough(Exception):
    """There is more text than will be kept."""


class _Out:
    def __init__(self, limit: int) -> None:
        self.parts: list[str] = []
        self.left = limit

    def add(self, text: str) -> None:
        self.parts.append(text)
        self.left -= len(text)
        if self.left < 0:
            raise _Enough

    @contextlib.contextmanager
    def titled(self, title: str):
        """A title that disappears again if nothing follows it, so that a file without text is seen to have none."""
        self.add(title)
        before = len(self.parts)
        yield
        if len(self.parts) == before:
            self.parts.pop()


class _Package:
    def __init__(self, data: bytes) -> None:
        self._zip = zipfile.ZipFile(io.BytesIO(data))
        self._names = set(self._zip.namelist())
        self._left = MAX_XML_BYTES

    def __contains__(self, name: str) -> bool:
        return name in self._names

    def any(self, prefix: str) -> bool:
        return any(n.startswith(prefix) for n in self._names)

    def parse(self, name: str, start: Callable[[str, dict], None], end: Callable[[str], None] = lambda _t: None,
              text: Callable[[str], None] = lambda _s: None) -> None:
        """Walks one part. Names come without their namespace, because the strict variant of the format uses others."""
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.buffer_text = True

        def no_doctype(*_a) -> None:
            raise OfficeError("that file contains a document type declaration, which an Office file never has")

        parser.StartDoctypeDeclHandler = no_doctype
        parser.StartElementHandler = lambda tag, attrs: start(_local(tag), _attributes(attrs))
        parser.EndElementHandler = lambda tag: end(_local(tag))
        parser.CharacterDataHandler = text
        with self._zip.open(name) as part:
            while chunk := part.read(65536):
                self._left -= len(chunk)
                if self._left < 0:
                    raise OfficeError("that file is too large once unpacked")
                parser.Parse(chunk, False)
        parser.Parse(b"", True)

    def relations(self, name: str) -> dict[str, tuple[str, str]]:
        """id -> (kind, part name) of the parts that `name` refers to ("" for the file itself)."""
        folder, base = posixpath.split(name)
        rels, found = posixpath.join(folder, "_rels", f"{base}.rels"), {}
        if rels not in self:
            return found

        def start(tag: str, a: dict) -> None:
            if tag == "Relationship" and a.get("TargetMode") != "External":
                target = a.get("Target", "")
                part = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
                found[a.get("Id", "")] = (a.get("Type", "").rsplit("/", 1)[-1], part)

        self.parse(rels, start)
        return found

    def main(self) -> str:
        for kind, part in self.relations("").values():
            if kind == "officeDocument" and part in self:
                return part
        raise OfficeError("that is not a complete Office file")


def _local(name: str) -> str:
    return name.rsplit(" ", 1)[-1]


def _attributes(attrs: dict[str, str]) -> dict[str, str]:
    """Where `id` and `r:id` stand side by side, `id` means the second: that is the one that names a part."""
    return {_local(k): attrs[k] for k in sorted(attrs, key=lambda k: " " in k)}


def office_text(ext: str, data: bytes, limit: int) -> str:
    """At most a little over `limit` characters; longer means that the rest was left out."""
    if data[:4] == b"\xd0\xcf\x11\xe0":
        raise OfficeError("that file is password-protected or in an old Office format; save it again without a password")
    read = _word if ext in WORD else _excel if ext in EXCEL else _powerpoint
    out = _Out(limit)
    try:
        read(_Package(data), out)
    except _Enough:
        pass
    except (zipfile.BadZipFile, zlib.error, expat.ExpatError, LookupError, EOFError, RuntimeError) as exc:
        raise OfficeError(f"could not read that file ({type(exc).__name__}); it may be damaged") from exc
    return "".join(out.parts).strip()


# ---------------------------------------------------------------- Word, and the text of a slide

def _paragraphs(pkg: _Package, part: str, out: _Out) -> None:
    """Paragraphs as lines, headings with #, list items with -, table rows with |. Deleted text of tracked changes has a
    tag of its own and is left out. `Fallback` repeats a text box for old readers."""
    line: list[str] = []
    state = {"mark": "", "skip": 0, "text": False, "cells": 0, "notes": False}

    def start(tag: str, a: dict) -> None:
        if tag == "Fallback":
            state["skip"] += 1
        elif tag == "t":
            state["text"] = True
        elif tag == "tab" and not a:  # with attributes it defines a tab stop
            line.append("\t")
        elif tag in ("br", "cr"):
            line.append(" " if state["cells"] else "\n")
        elif tag == "tc":
            state["cells"] += 1
        elif tag == "pStyle" and (m := re.match(r"(?i)heading\s*([1-6])$", a.get("val", ""))):
            state["mark"] = "#" * int(m[1]) + " "
        elif tag == "pStyle" and a.get("val", "").lower() == "title":
            state["mark"] = "# "
        elif tag == "numPr" and not state["mark"]:
            state["mark"] = "- "
        elif tag == "footnoteReference":
            line.append(f"[note {a.get('id', '?')}]")
        elif tag == "footnote" and a.get("type", "normal") == "normal":
            line.append(f"[note {a.get('id', '?')}] ")

    def end(tag: str) -> None:
        if tag == "Fallback":
            state["skip"] -= 1
        elif tag == "t":
            state["text"] = False
        elif tag == "tc":
            state["cells"] -= 1
            line.append(" | ")
        elif tag == "tr" and not state["cells"]:
            row = re.sub(r" +", " ", "".join(line)).rstrip(" ").removesuffix("|").rstrip()
            line.clear()
            if row.strip(" |"):
                out.add(f"{row}\n")
        elif tag == "p":
            if state["cells"]:
                line.append(" ")
            else:
                flush(state["mark"])
            state["mark"] = ""

    def flush(mark: str) -> None:
        body = "".join(line).strip()
        line.clear()
        if body:
            out.add(f"{mark}{body}\n")

    def text(s: str) -> None:
        if state["text"] and not state["skip"]:
            line.append(s)

    pkg.parse(part, start, end, text)


def _word(pkg: _Package, out: _Out) -> None:
    main = pkg.main()
    _paragraphs(pkg, main, out)
    for kind, part in pkg.relations(main).values():
        if kind == "footnotes" and part in pkg:
            out.add("\n")
            _paragraphs(pkg, part, out)


def _powerpoint(pkg: _Package, out: _Out) -> None:
    main = pkg.main()
    rels, order = pkg.relations(main), []

    def start(tag: str, a: dict) -> None:
        if tag == "sldId":
            order.append(a.get("id", ""))

    pkg.parse(main, start)
    slides = [rels[i][1] for i in order if i in rels] or [p for kind, p in rels.values() if kind == "slide"]
    for n, part in enumerate(slides, 1):
        with out.titled(f"\n## Slide {n}\n"):
            _paragraphs(pkg, part, out)
    if out.parts and pkg.any("ppt/notesSlides/"):
        out.add("\n[The speaker notes are not included]\n")


# ---------------------------------------------------------------- Excel

_BUILTIN_DATES = {*range(14, 23), *range(45, 48)}


def _is_date_format(code: str) -> bool:
    if re.search(r"\[[hms]+\]", code, re.I):
        return False  # a length of time, not a moment
    plain = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]|_.|\*.', "", code)  # without literal text, colours and padding
    return bool(re.search(r"[ymdhs]", plain, re.I)) and "general" not in plain.lower()


def _number(raw: str, is_date: bool, base: datetime) -> str:
    try:
        value = float(raw)
        if is_date and 0 <= value < 2_958_466:
            if value < 1:  # only a time of day
                return (base + timedelta(seconds=round(value * 86400))).strftime("%H:%M")
            day = value + 1 if base.year == 1899 and value < 60 else value  # Excel counts a 29 February 1900
            at = base + timedelta(seconds=round(day * 86400))
            return at.strftime("%Y-%m-%d" if at.time() == datetime.min.time() else "%Y-%m-%d %H:%M")
        if re.fullmatch(r"-?\d+", raw):
            return raw
        short = f"{value:.15g}"  # as Excel shows it: 0.3, and not 0.30000000000000004
        return raw if "e" in short else short
    except (ValueError, OverflowError):
        return raw


def _column(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + ord(ch.upper()) - 64
    return n


def _excel(pkg: _Package, out: _Out) -> None:
    main = pkg.main()
    rels = pkg.relations(main)
    parts = {kind: part for kind, part in rels.values()}
    worksheets = {part for kind, part in rels.values() if kind == "worksheet"}  # a chart can be a sheet too
    sheets: list[tuple[str, str, bool]] = []
    book = {"base": datetime(1899, 12, 30)}

    def workbook(tag: str, a: dict) -> None:
        if tag == "workbookPr" and a.get("date1904") in ("1", "true"):
            book["base"] = datetime(1904, 1, 1)
        elif tag == "sheet" and a.get("id") in rels:
            sheets.append((a.get("name", "Sheet"), rels[a["id"]][1], a.get("state", "visible") != "visible"))

    pkg.parse(main, workbook)
    strings = _shared_strings(pkg, parts["sharedStrings"]) if parts.get("sharedStrings", "") in pkg else []
    dates = _date_styles(pkg, parts["styles"]) if parts.get("styles", "") in pkg else set()
    for name, part, hidden in sheets:
        if hidden:
            out.add(f"\n[The hidden sheet \"{name}\" is not included]\n")
        elif part in worksheets and part in pkg:
            with out.titled(f"\n## Sheet: {name}\n"):
                _sheet(pkg, part, out, strings, dates, book["base"])


def _shared_strings(pkg: _Package, part: str) -> list[str]:
    strings: list[str] = []
    piece: list[str] = []
    state = {"text": False, "phonetic": False}

    def start(tag: str, _a: dict) -> None:
        if tag == "t":
            state["text"] = True
        elif tag == "rPh":
            state["phonetic"] = True

    def end(tag: str) -> None:
        if tag == "t":
            state["text"] = False
        elif tag == "rPh":
            state["phonetic"] = False
        elif tag == "si":
            strings.append("".join(piece))
            piece.clear()

    pkg.parse(part, start, end, lambda s: piece.append(s) if state["text"] and not state["phonetic"] else None)
    return strings


def _date_styles(pkg: _Package, part: str) -> set[str]:
    """Which cell styles show a number as a date. The file stores 24 December 2026 as 46380."""
    custom: dict[str, str] = {}
    found: set[str] = set()
    state = {"cells": False, "n": 0}

    def start(tag: str, a: dict) -> None:
        if tag == "numFmt":
            custom[a.get("numFmtId", "")] = a.get("formatCode", "")
        elif tag == "cellXfs":
            state["cells"] = True
        elif tag == "xf" and state["cells"]:
            fmt = a.get("numFmtId", "0")
            if _is_date_format(custom[fmt]) if fmt in custom else fmt.isdigit() and int(fmt) in _BUILTIN_DATES:
                found.add(str(state["n"]))
            state["n"] += 1

    def end(tag: str) -> None:
        if tag == "cellXfs":
            state["cells"] = False

    pkg.parse(part, start, end)
    return found


def _sheet(pkg: _Package, part: str, out: _Out, strings: list[str], dates: set[str], base: datetime) -> None:
    row: list[str] = []
    cell: dict = {}
    state = {"in": "", "column": 0}

    def start(tag: str, a: dict) -> None:
        if tag == "row":
            row.clear()
            state["column"] = 0
        elif tag == "c":
            cell.clear()
            cell.update(type=a.get("t", "n"), style=a.get("s", "0"), column=_column(a.get("r", "")), v="", f="")
        elif tag in ("v", "f", "t") and cell:
            state["in"] = "v" if tag == "t" else tag

    def end(tag: str) -> None:
        if tag in ("v", "f", "t"):
            state["in"] = ""
        elif tag == "c" and cell:
            value = shown()
            column = cell["column"] or state["column"] + 1
            if value:
                gap = min(max(0, column - state["column"] - 1), MAX_PADDING)
                row.extend([""] * gap)
                row.append(value)
                state["column"] = column
                out.left -= len(value)  # counted here too: one long text can be used in every cell of a row
                if out.left < 0:
                    out.parts.append(" | ".join(row))
                    raise _Enough
            cell.clear()
        elif tag == "row" and row:
            out.left += sum(map(len, row))
            out.add(" | ".join(row) + "\n")
            row.clear()

    def shown() -> str:
        raw, kind = cell["v"].strip(), cell["type"]
        if not raw:
            return f"={cell['f'].strip()}" if cell["f"].strip() else ""  # never calculated: the formula says more than nothing
        if kind == "s":
            text = strings[int(raw)] if raw.isdigit() and int(raw) < len(strings) else ""
            return " ".join(text.split())
        if kind == "b":
            return "TRUE" if raw == "1" else "FALSE"
        if kind == "n":
            return _number(raw, cell["style"] in dates, base)
        return " ".join(raw.split())

    def text(s: str) -> None:
        if state["in"] and cell:
            cell[state["in"]] += s

    pkg.parse(part, start, end, text)
