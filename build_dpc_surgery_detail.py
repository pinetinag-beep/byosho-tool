"""Streamlit版が使う dpc_surgery_detail.parquet を dpc_disease_cache.parquet から作り直す。

以前の dpc_surgery_detail.parquet（build_dpc.py の load_surgery_detail で作成）は、
疾患別手術別集計の手術の区分「99（手術なし）」を「件数_総計」、「97（定義テーブルに
ない手術）」を「件数_手術有」という名前の列に入れていて、名前と中身が合っていなかった
（01・02… の区分の手術が入っていない）。2026年12月、病気・手術ごとのDPCの集計
（build_dpc_disease.py → dpc_disease_cache.parquet。区分ごとの件数・平均在院日数）から
作り直す形に変えた。

列（1行＝年度×告示番号×診断群分類の上6桁）:
  件数_総計       … 公表された区分（10件以上）の件数の合計
  件数_手術有     … そのうち区分99（手術なし）以外の合計
  件数_手術なし   … 区分99
  在院日数_総計 / 在院日数_手術有 … 公表された区分の平均在院日数を件数で重み付けした平均
  在院日数_手術なし … 区分99の平均在院日数
「－」（10件未満と0件）の区分は含まないので、件数は「公表された分の合計」。

使い方:
  python build_dpc_surgery_detail.py
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

BASE = Path(__file__).parent
SRC = BASE / "dpc_disease_cache.parquet"
HOSP = BASE / "dpc_hospitals.parquet"
OUT = BASE / "dpc_surgery_detail.parquet"


def build() -> pd.DataFrame:
    d = pd.read_parquet(SRC)
    d["告示番号"] = pd.to_numeric(d["告示番号"]).astype("int32")
    d["年度"] = d["年度"].astype("int32")
    d["手術"] = d["手術"].astype(str)
    d["_p"] = d["件数"] * d["平均在院日数"]
    key = ["年度", "告示番号", "dpc6"]

    def agg(x: pd.DataFrame, suffix: str) -> pd.DataFrame:
        g = x.groupby(key).agg(n=("件数", "sum"), p=("_p", "sum"))
        return pd.DataFrame({f"件数_{suffix}": g["n"], f"在院日数_{suffix}": g["p"] / g["n"]})

    out = agg(d, "総計")
    out = out.join(agg(d[d["手術"] != "99"], "手術有"), how="left")
    out = out.join(agg(d[d["手術"] == "99"], "手術なし"), how="left")
    out = out.reset_index()

    names = d.drop_duplicates(["年度", "dpc6"])[["年度", "dpc6", "疾患名"]]
    out = out.merge(names, on=["年度", "dpc6"], how="left")
    out["MDC"] = "MDC" + out["dpc6"].str[:2]

    # 施設名はその年度のDPC調査の施設概要表から
    h = pd.read_parquet(HOSP, columns=["年度", "告示番号", "施設名"])
    h["告示番号"] = pd.to_numeric(h["告示番号"], errors="coerce")
    h = h.dropna(subset=["告示番号"]).astype({"年度": "int32", "告示番号": "int32"})
    h = h.drop_duplicates(["年度", "告示番号"])
    out = out.merge(h, on=["年度", "告示番号"], how="left")
    miss = out["施設名"].isna().sum()
    if miss:
        raise SystemExit(f"施設名が引けない行が {miss} 行あります（dpc_hospitals.parquet を確認）")

    cols = ["年度", "告示番号", "施設名", "MDC", "dpc6", "疾患名",
            "件数_総計", "件数_手術有", "件数_手術なし",
            "在院日数_総計", "在院日数_手術有", "在院日数_手術なし"]
    out = out[cols].sort_values(["年度", "告示番号", "dpc6"]).reset_index(drop=True)
    for c in cols[6:]:
        out[c] = out[c].astype("float32")
    return out


def main() -> None:
    out = build()
    # Streamlit版は（年度, 告示番号）・疾患名で述語プッシュダウンして読むので、この順で書く
    out.to_parquet(OUT, index=False, compression="zstd", row_group_size=900_000)
    for y, g in out.groupby("年度"):
        print(f"{y}: {len(g):,}行・{g['告示番号'].nunique():,}病院・"
              f"件数_総計 {int(g['件数_総計'].sum()):,}（手術有 {int(g['件数_手術有'].sum()):,}"
              f"／手術なし {int(g['件数_手術なし'].sum()):,}）")
    print(f"→ {OUT.name}")


if __name__ == "__main__":
    main()
