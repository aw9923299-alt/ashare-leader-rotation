"""Reconcile missing glass pickup locations against the CZCE daily workbook."""

from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from scripts.sync_phase19_hard_data import warehouse_site

WORKBOOK = "FutureDataWhsheet.xlsx"
MAX_WORKBOOK_BYTES = 2_000_000
FG_PICKUP_FACTORIES = {"0922", "0923"}


def official_url(current):
    return f"https://www.czce.com.cn/cn/DFSStaticFiles/Future/{current:%Y/%Y%m%d}/{WORKBOOK}"


def read_rows(raw):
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


def official_glass(raw, current):
    active = False
    groups = defaultdict(list)
    site = None
    for row in read_rows(raw):
        label = row.get("A", "")
        if re.search(r"品种\s*[:：]\s*玻璃\s*FG\b", label):
            if current.isoformat() not in label or not re.search(r"单位\s*[:：]\s*张", label):
                raise ValueError("CZCE glass workbook date or unit differs")
            active = True
        elif active:
            if label == "仓库编号":
                if [row.get(k) for k in "CDE"] != ["提货地点", "仓单数量", "当日增减"]:
                    raise ValueError("Unexpected CZCE glass pickup columns")
            elif label == "总计":
                total = counts(row["D"], row["E"])
                detailed = [qty for entries in groups.values() for _, qty in entries]
                if not detailed or tuple(map(sum,zip(*detailed))) != total:
                    raise ValueError("CZCE glass detail and total differ")
                return groups, total[0]
            elif label == "小计":
                if not site or tuple(map(sum,zip(*(qty for _,qty in groups[site])))) != counts(row["D"],row["E"]):
                    raise ValueError("CZCE glass detail and subtotal differ")
                site = None
            elif label or "D" in row:
                if label:
                    if not re.fullmatch(r"[0-9]{3,4}",label):
                        raise ValueError("Unexpected CZCE glass warehouse number")
                    site = label.zfill(4)
                if not site:
                    raise ValueError("CZCE glass detail without a warehouse")
                groups[site].append((row.get("C", ""), counts(row["D"],row["E"])))
    raise ValueError("CZCE glass daily table not found")


def reconcile_glass(rows, current, read_official):
    indexes = defaultdict(list)
    for index, row in enumerate(rows):
        wh_id = str(row.get("wh_id") or "").strip().zfill(4)
        if (re.fullmatch(r"[0-9]{4}",wh_id) and wh_id != "0000" and row["unit"] == "张"
                and not str(row.get("place") or "").strip()
                and re.fullmatch(r"FG(?:\.(?:CZCE|ZCE))?",row["symbol"] or "",re.IGNORECASE)):
            indexes[warehouse_site(row,row["warehouse"])].append(index)
    ambiguous = {key: idx for key,idx in indexes.items()
                 if len(idx)>1 and (str(key[0]).zfill(4) in FG_PICKUP_FACTORIES
                                    or len({rows[i]["vol"] for i in idx})>1)}
    if not ambiguous:
        return rows, None
    raw = read_official(current)
    official, total = official_glass(raw,current)
    updated = list(rows)
    for key, indexes in ambiguous.items():
        site = str(key[0]).zfill(4)
        eligible = official.get(site, [])
        got = [counts(rows[i]["vol"], rows[i]["vol_chg"]) for i in indexes]
        if (len(eligible)<2 or len({point for point,_ in eligible if point}) != len(eligible)
                or Counter(got) != Counter(qty for _,qty in eligible)):
            raise ValueError(f"CZCE glass pickup records differ for warehouse {site}")
        pick = defaultdict(list)
        for point, qty in eligible:
            pick[qty].append(point)
        for index, qty in zip(indexes,got,strict=True):
            updated[index] = dict(rows[index], place=pick[qty].pop())
    return updated, dict(source_url=official_url(current),sha256=sha256(raw).hexdigest(),verified_total=total)


def local_workbook(root, current, download):
    path = Path(root)/"cn_futures/evidence/czce"/current.strftime("%Y%m%d")/WORKBOOK
    if path.is_file():
        return path.read_bytes()
    raw = download(official_url(current))
    if len(raw)>MAX_WORKBOOK_BYTES:
        raise ValueError("CZCE workbook exceeds size limit")
    official_glass(raw,current)
    path.parent.mkdir(parents=True,exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_bytes(raw)
    partial.replace(path)
    return raw
