"""Reconcile missing pickup locations against the CZCE daily workbook."""

from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from unicodedata import normalize
from urllib.error import HTTPError
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from scripts.sync_phase19_hard_data import numeric, warehouse_site

WORKBOOK = "FutureDataWhsheet.xlsx"
LEGACY_WORKBOOK = "FutureDataWhsheet.xls"
XLS_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
MAX_WORKBOOK_BYTES = 2_000_000
PICKUP_PRODUCTS = {"FG": "玻璃", "MA": "甲醇"}


def official_url(current, filename=WORKBOOK):
    return f"https://www.czce.com.cn/cn/DFSStaticFiles/Future/{current:%Y/%Y%m%d}/{filename}"


def read_legacy_rows(raw):
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=raw, on_demand=True)
        try:
            if book.nsheets != 1:
                raise ValueError("Unexpected sheet count in CZCE legacy workbook")
            sheet = book.sheet_by_index(0)
            for index in range(sheet.nrows):
                row = {}
                for col, value, kind in zip("ABCDEFGH", sheet.row_values(index), sheet.row_types(index)):
                    if value == "":
                        continue
                    if kind == xlrd.XL_CELL_ERROR:
                        value = xlrd.error_text_from_code.get(value, "#ERROR")
                    elif isinstance(value, float):
                        value = format(value, ".15g")
                    row[col] = str(value).strip()
                yield row
        finally:
            book.release_resources()
    except xlrd.XLRDError as exc:
        raise ValueError("Invalid CZCE legacy workbook") from exc


def read_rows(raw):
    if len(raw) > MAX_WORKBOOK_BYTES:
        raise ValueError("CZCE workbook exceeds size limit")
    if raw.startswith(XLS_MAGIC):
        yield from read_legacy_rows(raw)
        return
    with ZipFile(BytesIO(raw)) as book:
        names = book.namelist()

        def xml(name):
            if book.getinfo(name).file_size > 12_000_000:
                raise ValueError("CZCE workbook part exceeds size limit")
            return ET.fromstring(book.read(name))

        def strings(root):
            return "".join(item.text or "" for item in root.findall(".//{*}t")).strip()

        shared = [strings(row) for row in xml("xl/sharedStrings.xml")] if "xl/sharedStrings.xml" in names else []
        sheet, = (name for name in names if re.fullmatch(r"xl/worksheets/sheet[0-9]+\.xml", name))
        for row in xml(sheet).findall(".//{*}row"):
            cells = {}
            for cell in row.findall("{*}c"):
                val = cell.findtext("{*}v")
                if cell.get("t") == "inlineStr":
                    val = strings(cell)
                elif val is not None and cell.get("t") == "s":
                    val = shared[int(val)]
                if val is not None:
                    cells[cell.attrib["r"].rstrip("0123456789")] = val.strip()
            yield cells


def counts(volume, change):
    quantities = tuple(float(x) for x in (volume, change))
    if quantities[0] < 0 or not all(x.is_integer() for x in quantities):
        raise ValueError("Invalid CZCE warehouse count")
    return tuple(map(int, quantities))


def official_pickups(raw, current, product):
    active = False
    groups = defaultdict(list)
    site = None
    columns = None
    product_heading = rf"品种\s*[:：]\s*{PICKUP_PRODUCTS[product]}\s*{product}\b"
    for row in read_rows(raw):
        label = row.get("A", "")
        if re.search(product_heading, label):
            if current.isoformat() not in label or not re.search(r"单位\s*[:：]\s*张", label):
                raise ValueError("CZCE workbook date or unit differs")
            active = True
        elif active:
            if label == "仓库编号":
                header = tuple(normalize("NFKC",row.get(k,"")) for k in "CDEF")
                if header[:3] == ("提货地点","仓单数量","当日增减"):
                    columns = "D", "E", None
                elif header == ("提货地点","仓单数量(完税)","仓单数量(保税)","当日增减") and product == "MA":
                    columns = "D", "F", "E"
                else:
                    raise ValueError("Unexpected CZCE pickup columns")
                continue
            if not (label or "D" in row):
                continue
            if columns is None:
                raise ValueError("Missing CZCE pickup columns")
            vol, change, bonded = columns
            qty = counts(row[vol],row[change])
            if bonded:
                qty = qty[0] + counts(row[bonded],0)[0], qty[1]
            if label == "总计":
                detailed = [qty for entries in groups.values() for _, qty in entries]
                if not detailed or tuple(map(sum,zip(*detailed))) != qty:
                    raise ValueError("CZCE detail and total differ")
                return groups, qty[0]
            elif label == "小计":
                if not site or tuple(map(sum,zip(*(detail for _,detail in groups[site])))) != qty:
                    raise ValueError("CZCE detail and subtotal differ")
                site = None
            else:
                if label:
                    if not re.fullmatch(r"[0-9]{3,4}",label):
                        raise ValueError("Unexpected CZCE warehouse number")
                    site = label.zfill(4)
                if not site:
                    raise ValueError("CZCE detail without a warehouse")
                groups[site].append((row.get("C", ""), qty))
    raise ValueError("CZCE daily pickup table not found")


def reconcile_pickups(rows, current, product, read_official):
    indexes = defaultdict(list)
    for index, row in enumerate(rows):
        wh_id = str(row.get("wh_id") or "").strip().zfill(4)
        if (re.fullmatch(r"[0-9]{4}",wh_id) and wh_id != "0000" and row["unit"] == "张"
                and not str(row.get("place") or "").strip()
                and re.fullmatch(rf"{product}(?:\.(?:CZCE|ZCE))?",row["symbol"] or "",re.IGNORECASE)):
            indexes[warehouse_site(row,row["warehouse"])].append(index)
    ambiguous, dropped = {}, set()
    for key, group in indexes.items():
        if len(group) < 2:
            continue
        volumes = [numeric(rows[i]["vol"]) for i in group]
        if None in volumes or sum(volume > 0 for volume in volumes) > 1:
            ambiguous[key] = group
            continue
        # Zero-volume rows add nothing to the warehouse total.
        keep = group[volumes.index(max(volumes))]
        dropped.update(i for i in group if i != keep)
    if not ambiguous:
        return [row for i, row in enumerate(rows) if i not in dropped], None
    raw = read_official(current)
    official, total = official_pickups(raw,current,product)
    updated = list(rows)
    for key, indexes in ambiguous.items():
        site = str(key[0]).zfill(4)
        eligible = official.get(site, [])
        got = [counts(rows[i]["vol"], rows[i]["vol_chg"]) for i in indexes]
        if (len(eligible)<2 or len({point for point,_ in eligible if point}) != len(eligible)
                or Counter(got) != Counter(qty for _,qty in eligible)):
            raise ValueError(f"CZCE pickup records differ for warehouse {site}")
        pick = defaultdict(list)
        for point, qty in eligible:
            pick[qty].append(point)
        for index, qty in zip(indexes,got,strict=True):
            updated[index] = dict(rows[index], place=pick[qty].pop())
    filename = LEGACY_WORKBOOK if raw.startswith(XLS_MAGIC) else WORKBOOK
    return ([row for i, row in enumerate(updated) if i not in dropped],
            dict(source_url=official_url(current, filename), sha256=sha256(raw).hexdigest(), verified_total=total))


def local_workbook(root, current, download):
    base = Path(root)/"cn_futures/evidence/czce"/current.strftime("%Y%m%d")
    path = base/WORKBOOK
    for cached in (path, base/LEGACY_WORKBOOK):
        if cached.is_file():
            return cached.read_bytes()
    try:
        raw = download(official_url(current))
    except HTTPError as exc:
        if exc.code != 404:
            raise
        path = base/LEGACY_WORKBOOK
        raw = download(official_url(current, path.name))
    magic = XLS_MAGIC if path.name == LEGACY_WORKBOOK else b"PK"
    if len(raw) > MAX_WORKBOOK_BYTES or not raw.startswith(magic):
        raise ValueError("Unexpected CZCE workbook format or size")
    path.parent.mkdir(parents=True,exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_bytes(raw)
    partial.replace(path)
    return raw
