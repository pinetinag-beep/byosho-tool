"""病床機能報告（病院票）から、救急医療の認定・告示と、特定機能病院・地域医療支援病院の承認の有無を取り出す。

病院票（全国1ファイル）には「三次救急医療施設の認定の有無」「二次救急医療施設の認定の有無」
「救急告示病院の告示の有無」「特定機能病院の承認の有無」「地域医療支援病院の承認の有無」の列があり、
病院が「有り」「無し」で報告している。これまでの取込み（build_byosho_r7.py）は人員・設備しか使っていなかった。

    python build_byosho_role.py <病院票.xlsx> [<病院票.xlsx> ...]
    （年度ごとの病院票。ファイル名は自由。病棟票・様式2は列が無いので読み飛ばす）

年度は「設置主体（2025（令和７）年7月1日時点）」の列名の年で決める（ファイル名やIDは信用しない。
CLAUDE.md「年度ラベルの落とし穴」）。値は病院の報告のままで補正しない。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import pandas as pd

OUT = Path(__file__).resolve().parent / "byosho_role_cache.parquet"

# 出力の列名 → 病院票の列名に含まれる語
FLAGS = {
    "sanji": "三次救急医療施設の認定の有無",
    "niji": "二次救急医療施設の認定の有無",
    "kokuji": "救急告示病院の告示の有無",
    "tokutei": "特定機能病院の承認の有無",
    "chiiki": "地域医療支援病院の承認の有無",
}


def _col(cols, *keys):
    for c in cols:
        if all(k in str(c) for k in keys):
            return c
    return None


def read_hosp_file(path: Path) -> pd.DataFrame | None:
    head = pd.read_excel(path, header=4, nrows=0)
    cols = list(head.columns)
    code = _col(cols, "オープンデータ", "医療機関コード")
    year_col = _col(cols, "設置主体", "時点")
    found = {k: _col(cols, v) for k, v in FLAGS.items()}
    if not (code and year_col and all(found.values())):
        return None
    df = pd.read_excel(path, header=4, skiprows=[5], dtype=str, usecols=[code, *found.values()])
    year = int(re.search(r"(20\d\d)", str(year_col)).group(1))
    out = pd.DataFrame({"code": df[code].astype(str).str.strip().str.zfill(10), "year": year})
    for k, c in found.items():
        v = df[c].fillna("").astype(str).str.strip()
        bad = set(v.unique()) - {"有り", "無し", ""}
        if bad:
            sys.exit(f"{path.name}: {c} に想定外の値 {sorted(bad)[:5]}")
        out[k] = (v == "有り").astype(int)
    out = out[out["code"].str.fullmatch(r"\d{10}")]
    return out.drop_duplicates("code")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args()
    parts = []
    for p in map(Path, a.files):
        d = read_hosp_file(p)
        if d is None:
            print(f"  スキップ（病院票ではない）: {p.name}")
            continue
        print(f"  {p.name}: {d['year'].iloc[0]}年7月1日時点 {len(d):,}病院  "
              + "  ".join(f"{k}={d[k].sum():,}" for k in FLAGS))
        parts.append(d)
    if not parts:
        sys.exit("病院票が見つかりません")
    df = pd.concat(parts, ignore_index=True)
    if df.duplicated(["code", "year"]).any():
        sys.exit("同じ年度の病院票が2つあります")
    df = df.sort_values(["year", "code"]).reset_index(drop=True)
    df.to_parquet(a.out, index=False)
    print(f"→ {a.out}（{len(df):,}行・{df['year'].nunique()}年度）")


if __name__ == "__main__":
    main()
