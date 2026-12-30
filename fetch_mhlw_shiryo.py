"""厚労省の会議の資料を、一覧（mhlw_shiryo.csv）から取り直して文字にする。

記事を書く時に、ARTICLE_NOTES.md の数字の前後や注記を確かめるためのもの。
PDFは大きい（全部で約470MB）ので、リポジトリには一覧だけを置く。

  python fetch_mhlw_shiryo.py 001699764 001785587   # 番号で
  python fetch_mhlw_shiryo.py --meeting 医療部会 --from 2026-11-01
  python fetch_mhlw_shiryo.py --word 紹介手数料     # 取ってある文字の中を探す

取ったものは mhlw_shiryo_raw/（git管理外）に入る。文字にするには pdftotext が要る。
文字のファイルでは、ページの頭に <ページ番号> が付く。
新しい回を読んだら、一覧に行を足すこと。
"""
import argparse
import csv
import html
import re
import subprocess
import time
import unicodedata
import urllib.request
from pathlib import Path

BASE = Path(__file__).parent
LIST = BASE / "mhlw_shiryo.csv"
OUT = BASE / "mhlw_shiryo_raw"


def rows():
    with open(LIST, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def to_text(path):
    if path.suffix == ".html":
        t = path.read_text(encoding="utf-8", errors="ignore")
        t = re.sub(r"(?s)<(script|style)\b.*?</\1>|<!--.*?-->", "", t)
        t = html.unescape(re.sub(r"<[^>]+>", "\n", t))
        return re.sub(r"\n\s*\n+", "\n", t)
    r = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, check=True)
    pages = r.stdout.decode("utf-8", "ignore").rstrip("\f").split("\f")
    if b"language pack" in r.stderr:
        # 日本語の書体が埋め込まれていないPDFは pdftotext だと文字が抜けるので、pdfplumber で読む
        import pdfplumber
        with pdfplumber.open(path) as p:
            pages = [q.extract_text() or "" for q in p.pages]
    if not "".join(pages).strip():
        print(f"文字が入っていない（画像だけのPDF）: {path.name}")
    return "\n".join(f"<{i}>\n{p}" for i, p in enumerate(pages, 1))


def get(r):
    pdf = r["URL"].endswith(".pdf")
    src = OUT / (r["ファイル名"] + (".pdf" if pdf else ".html"))
    txt = OUT / (r["ファイル名"] + ".txt")
    if txt.exists():
        return txt
    if not src.exists():
        data = fetch(r["URL"])
        if pdf and not data.startswith(b"%PDF"):
            raise ValueError("PDFではないものが返った（ページが移った可能性）")
        src.write_bytes(data)
        time.sleep(1)
    txt.write_text(f"# {r['会議']} {r['開催日']} {r['題名']}\n# {r['URL']}\n" + to_text(src), encoding="utf-8")
    return txt


def search(word):
    n = unicodedata.normalize("NFKC", word)
    for p in sorted(OUT.glob("*.txt")):
        page = "-"
        for line in p.read_text(encoding="utf-8").splitlines():
            m = re.fullmatch(r"<(\d+)>", line)
            if m:
                page = m.group(1)
            elif n in re.sub(r"\s+", "", unicodedata.normalize("NFKC", line)):
                print(f"{p.stem} p.{page}: {' '.join(line.split())[:160]}")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("ids", nargs="*", help="資料の番号（URLの最後の9桁）")
    a.add_argument("--meeting", help="会議の名前の一部")
    a.add_argument("--from", dest="since", help="この日以降（YYYY-MM-DD）")
    a.add_argument("--all", action="store_true", help="一覧の全部（約470MB）")
    a.add_argument("--word", help="取ってある文字の中を探す")
    o = a.parse_args()
    if o.word:
        return search(o.word)
    if not (o.ids or o.meeting or o.since or o.all):
        a.error("番号・--meeting・--from・--all のどれかを付ける")
    OUT.mkdir(exist_ok=True)
    known = rows()
    for i in o.ids:
        if not any(i in r["URL"] for r in known):
            print(f"一覧に無い: {i}")
    done = set()
    for r in known:
        if (o.ids and not any(i in r["URL"] for i in o.ids)) or (o.meeting and o.meeting not in r["会議"]) \
                or (o.since and r["開催日"] < o.since) or r["URL"] in done:
            continue
        done.add(r["URL"])
        try:
            print(get(r).relative_to(BASE))
        except Exception as e:
            print(f"取れなかった: {r['URL']} {e}")


if __name__ == "__main__":
    main()
