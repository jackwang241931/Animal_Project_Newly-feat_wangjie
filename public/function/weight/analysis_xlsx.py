"""Streaming, typed XLSX reads without building a Python Cell for every value.

Only reads OOXML. Formula caches, dates, blanks and original text are preserved;
no workbook is modified, recalculated or exported here.
"""
from __future__ import annotations

import posixpath
from datetime import datetime
from xml.etree import ElementTree as ET
from zipfile import ZipFile

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


class AnalysisWorkbook:
    def __init__(self, path, cancel=lambda: False):
        from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format
        from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900

        self.cancel = cancel
        self.zip = ZipFile(path)
        try:
            workbook = ET.fromstring(self.zip.read("xl/workbook.xml"))
            properties = workbook.find(NS + "workbookPr")
            self.epoch = (
                CALENDAR_MAC_1904
                if properties is not None
                and properties.get("date1904") in {"1", "true"}
                else CALENDAR_WINDOWS_1900
            )
            relations = ET.fromstring(self.zip.read("xl/_rels/workbook.xml.rels"))
            targets = {
                r.get("Id"): r.get("Target")
                for r in relations
                if r.get("TargetMode") != "External"
            }
            self.sheets = {}
            for sheet in workbook.find(NS + "sheets"):
                target = targets.get(sheet.get(REL))
                if target:
                    name = (
                        target.lstrip("/")
                        if target.startswith("/")
                        else posixpath.normpath("xl/" + target)
                    )
                    self.sheets[sheet.get("name")] = name
            self.date_styles = set()
            if "xl/styles.xml" in self.zip.namelist():
                styles = ET.fromstring(self.zip.read("xl/styles.xml"))
                formats = dict(BUILTIN_FORMATS)
                custom = styles.find(NS + "numFmts")
                if custom is not None:
                    formats.update(
                        {
                            int(n.get("numFmtId")): n.get("formatCode", "")
                            for n in custom
                        }
                    )
                xfs = styles.find(NS + "cellXfs")
                if xfs is not None:
                    self.date_styles = {
                        i
                        for i, xf in enumerate(xfs)
                        if is_date_format(formats.get(int(xf.get("numFmtId", 0)), ""))
                    }
            self.shared = []
            if "xl/sharedStrings.xml" in self.zip.namelist():
                with self.zip.open("xl/sharedStrings.xml") as stream:
                    context = ET.iterparse(stream, events=("start", "end"))
                    _, root = next(context)
                    for event, element in context:
                        if event == "end" and element.tag == NS + "si":
                            if cancel():
                                raise InterruptedError()
                            self.shared.append(
                                "".join(n.text or "" for n in element.iter(NS + "t"))
                            )
                            root.clear()
        except BaseException:
            self.zip.close()
            raise

    def close(self):
        self.zip.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def rows(self, name):
        from openpyxl.utils.datetime import from_excel

        with self.zip.open(self.sheets[name]) as stream:
            context = ET.iterparse(stream, events=("start", "end"))
            sheet_data = None
            for event, element in context:
                if event == "start" and element.tag == NS + "sheetData":
                    sheet_data = element
                if event != "end" or element.tag != NS + "row":
                    continue
                if self.cancel():
                    raise InterruptedError()
                values = []
                for cell in element:
                    if cell.tag != NS + "c":
                        continue
                    ref = cell.get("r", "A1")
                    column = 0
                    for letter in ref:
                        if not letter.isalpha():
                            break
                        column = column * 26 + ord(letter.upper()) - 64
                    if column > len(values):
                        values.extend([None] * (column - len(values)))
                    kind = cell.get("t")
                    raw = cell.findtext(NS + "v")
                    if kind == "inlineStr":
                        strings = list(cell.iter(NS + "t"))
                        value = (
                            "".join(n.text or "" for n in strings) if strings else None
                        )
                    elif raw in (None, ""):
                        value = None
                    elif kind == "s":
                        value = self.shared[int(raw)]
                    elif kind == "b":
                        value = raw == "1"
                    elif kind in {"str", "e"}:
                        value = raw
                    elif kind == "d":
                        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    else:
                        value = float(raw) if "." in raw or "e" in raw or "E" in raw else int(raw)
                        if int(cell.get("s", 0)) in self.date_styles:
                            value = from_excel(value, self.epoch)
                    values[column - 1] = value
                yield values
                element.clear()
                if sheet_data is not None:
                    sheet_data.clear()
