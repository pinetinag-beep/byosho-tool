"""サイトマップに載せたURLのうち、新しく載ったものと更新日（lastmod）が変わったものを IndexNow で知らせる。

IndexNow は Bing・Yandex などが使う仕組みで、ChatGPT の検索や Copilot は Bing の検索データを使う
（Google は IndexNow を使わず、サイトマップを読む）。サーバーの deploy/update.sh が、サイトを
作り直して再起動した後に実行する。送ったURLと更新日は data/indexnow_state.json に残し、次からは
変わった分だけを送る（毎月の名簿の取り込みで、取り込んだ県のページだけが送られる）。

  python kijun_web/indexnow.py          # 送る
  python kijun_web/indexnow.py --dry-run  # 送らずに件数だけ出す
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from kijun_web import app as A  # noqa: E402

STATE = HERE / "data" / "indexnow_state.json"
ENDPOINT = "https://api.indexnow.org/indexnow"
BATCH = 10_000   # IndexNow の1回あたりの上限


def sitemap_urls() -> dict[str, str]:
    """サイトマップの全URLと lastmod（無ければ空文字）。"""
    idx = A.sitemap_index().body.decode()
    out: dict[str, str] = {}
    for part in re.findall(r"/sitemap-([\w-]+)\.xml", idx):
        body = A.sitemap_part(part).body.decode()
        for loc, lm in re.findall(r"<loc>([^<]+)</loc>(?:<lastmod>([^<]+)</lastmod>)?", body):
            out[loc.replace("&amp;", "&")] = lm
    return out


def submit(urls: list[str]) -> None:
    host = urlparse(A.SITE_URL).netloc
    for i in range(0, len(urls), BATCH):
        body = json.dumps({"host": host, "key": A.INDEXNOW_KEY,
                           "keyLocation": f"{A.SITE_URL}/{A.INDEXNOW_KEY}.txt",
                           "urlList": urls[i:i + BATCH]}).encode()
        req = urllib.request.Request(ENDPOINT, data=body, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=60) as r:
            print(f"IndexNow: {len(urls[i:i + BATCH])}件 → {r.status}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    if urlparse(A.SITE_URL).netloc != "medilenz.jp":
        print(f"本番のドメインではないので送りません（{A.SITE_URL}）")
        return 0
    now = sitemap_urls()
    prev = json.loads(STATE.read_text()) if STATE.exists() else {}
    changed = [u for u, lm in now.items() if u not in prev or prev[u] != lm]
    print(f"サイトマップ {len(now):,}件のうち、新しい・更新されたURL {len(changed):,}件")
    if not changed or args.dry_run:
        return 0
    submit(changed)
    STATE.write_text(json.dumps(now, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
