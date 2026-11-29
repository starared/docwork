"""Excel 验证：生成原件保留不动，在副本上用 LibreOffice 重算后检查。

检查项：错误值；公式引用区域是否在规格声明的数据区域内；简单汇总公式与独立计算结果比对；
规格中声明的关键结果（pandas 计算）比对；图表、条件格式、数据验证是否都存在。
同时输出重算后的值，用于网页表格预览。
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.utils import column_index_from_string, get_column_letter

from ..spec.workbook import Workbook
from . import office, ooxml

ERRORS = ("#REF!", "#NAME?", "#DIV/0!", "#VALUE!", "#N/A", "#NUM!", "#NULL!", "Err:")
_REF = re.compile(r"\$?([A-Za-z]{1,3})\$?(\d+)(?::\$?([A-Za-z]{1,3})\$?(\d+))?")
_SIMPLE = re.compile(r"^=\s*(SUM|AVERAGE|MIN|MAX|COUNT|COUNTA)\(\s*\$?([A-Z]{1,3})\$?(\d+)\s*:\s*\$?([A-Z]{1,3})\$?(\d+)\s*\)\s*$", re.I)


def verify(original: Path, spec: Workbook, workdir: Path, expected_counts: dict | None = None, cancel=None) -> dict:
    recalced = office.recalc_copy(original, workdir, cancel=cancel)
    vals = load_workbook(recalced, data_only=True)
    forms = load_workbook(original)
    problems: list[dict] = []
    preview: dict = {}
    declared = {s.name.lower(): s.data_range for s in spec.sheets}
    for s in spec.sheets:
        if s.name not in vals.sheetnames:
            problems.append({"sheet": s.name, "kind": "missing_sheet", "message": f"工作表“{s.name}”不存在"})
            continue
        wv, wf = vals[s.name], forms[s.name]
        nrows, ncols = s.data_range
        grid = []
        for r in range(1, min(nrows, 500) + 1):
            row = []
            for c in range(1, min(ncols, 50) + 1):
                v = wv.cell(row=r, column=c).value
                row.append(_jsonable(v))
            grid.append(row)
        preview[s.name] = {"id": s.id, "rows": grid, "truncated": nrows > 500 or ncols > 50,
                           "formats": [c.number_format for c in s.columns]}
        for row in wf.iter_rows(min_row=1, max_row=nrows, max_col=ncols):
            for cell in row:
                f = cell.value
                v = wv[cell.coordinate].value
                if isinstance(v, str) and v.startswith(ERRORS):
                    problems.append({"sheet": s.name, "cell": cell.coordinate, "kind": "error_value", "message": f"{cell.coordinate} 计算结果为 {v}"})
                if not (isinstance(f, str) and f.startswith("=")):
                    continue
                for address, sheet_name, m in _cell_references(f, s.name):
                    if sheet_name.lower() not in declared:
                        problems.append({"sheet": s.name, "cell": cell.coordinate, "kind": "bad_ref", "message": f"{cell.coordinate} 引用了不存在的工作表 {sheet_name}"})
                        continue
                    rr, cc = declared[sheet_name.lower()]
                    c1, r1 = column_index_from_string(m[1]), int(m[2])
                    c2 = column_index_from_string(m[3]) if m[3] else c1
                    r2 = int(m[4]) if m[4] else r1
                    if max(r1, r2) > rr or max(c1, c2) > cc:
                        extent = f"{get_column_letter(cc)}{rr}" if cc and rr else "空表"
                        problems.append({"sheet": s.name, "cell": cell.coordinate, "kind": "ref_out_of_range",
                                         "message": f"{cell.coordinate} 的公式引用 {address} 超出了数据区域（{extent}）"})
                sm = _SIMPLE.match(f)
                if sm and isinstance(v, (int, float)):
                    func = sm.group(1).upper()
                    a1, b1, a2, b2 = sm.group(2), int(sm.group(3)), sm.group(4), int(sm.group(5))
                    nums, nonempty = [], 0
                    for rr_ in range(b1, b2 + 1):
                        for cc_ in range(column_index_from_string(a1), column_index_from_string(a2) + 1):
                            x = wv.cell(row=rr_, column=cc_).value
                            if x not in (None, ""):
                                nonempty += 1
                            if isinstance(x, (int, float)) and not isinstance(x, bool):
                                nums.append(float(x))
                    calc = {"SUM": sum(nums), "AVERAGE": (sum(nums) / len(nums)) if nums else None, "MIN": min(nums) if nums else 0,
                            "MAX": max(nums) if nums else 0, "COUNT": len(nums), "COUNTA": nonempty}[func]
                    if calc is not None and not _close(calc, v):
                        problems.append({"sheet": s.name, "cell": cell.coordinate, "kind": "mismatch",
                                         "message": f"{cell.coordinate} 的 {func} 结果 {v} 与独立计算 {calc:g} 不一致"})
        for e in s.expected:
            target = wv[e.cell]
            expected = e.value
            if expected is None:
                start = e.sum_from_row
                if start is None or start > target.row or target.row > nrows or target.column > ncols:
                    problems.append({"sheet": s.name, "cell": e.cell, "kind": "bad_ref",
                                     "message": f"{e.cell} 的合计校验范围超出数据区域"})
                    continue
                # 使用声明的来源范围，即使合计公式本身被误改，也仍能发现差异。
                inputs = (wv.cell(r, target.column).value for r in range(start, target.row))
                expected = sum(x for x in inputs if isinstance(x, (int, float)) and not isinstance(x, bool))
            v = target.value
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not _close(expected, v, e.tolerance):
                problems.append({"sheet": s.name, "cell": e.cell, "kind": "expected_mismatch",
                                 "message": f"{e.cell} 的结果 {v} 与独立计算的 {expected:g} 不一致"})
    inv = ooxml.inventory(original)
    if expected_counts:
        for k, label, invk in (("charts", "图表", "charts"), ("cond_formats", "条件格式", "cond_formats"), ("validations", "数据验证", "data_validations")):
            if expected_counts.get(k, 0) > inv.get(invk, 0):
                problems.append({"kind": "missing_element", "message": f"{label}应有 {expected_counts[k]} 个，文件中只有 {inv.get(invk, 0)} 个"})
    return {"ok": not problems, "problems": problems, "preview": preview, "inventory": inv}


def _cell_references(formula: str, current_sheet: str):
    try:
        tokens = Tokenizer(formula).items
    except (TokenizerError, IndexError):
        # 对 openpyxl 无法分词的公式，仍使用 LibreOffice 的实际重算结果检查错误。
        return
    for token in tokens:
        if token.type != "OPERAND" or token.subtype != "RANGE":
            continue
        start, _, end = token.value.partition(":")
        # Excel 允许范围的两个端点各自指定表名。三维引用 Sheet1:Sheet3!A1
        # 不属于单表范围，由重算结果检查。
        if "!" in end and "!" not in start and not _REF.fullmatch(start):
            continue
        addresses = (start, end) if "!" in end else (token.value,)
        for address in addresses:
            sheet, _, cell_range = address.rpartition("!")
            if match := _REF.fullmatch(cell_range):
                if sheet.startswith("'") and sheet.endswith("'"):
                    sheet = sheet[1:-1].replace("''", "'")
                yield address, sheet or current_sheet, match


def _close(a: float, b: float, tol: float = 1e-6) -> bool:
    return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=max(tol, 1e-9))


def _jsonable(v):
    if v is None or isinstance(v, (int, float, str, bool)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return v
    return str(v)
