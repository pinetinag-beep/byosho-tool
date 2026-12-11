"""使い方のページ（/guide/howto/…）の画面写真を撮り直す。

画面の形を変えたら、手元でサイトを動かしてから実行する:
    python3 -m uvicorn kijun_web.app:app --port 8765   # 別の端末で
    python3 kijun_web/make_howto_shots.py               # → kijun_web/static/howto/*.webp と shots.json

撮る画面と番号の印（①②…）は howto_shots.js（Node の Playwright）に書いてある。
番号は各ページの手順（templates/howto_*.html）と合わせること。
"""
import argparse
import json
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
OUT = HERE / "static" / "howto"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8765", help="撮影するサイトのURL")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    sizes = {}
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["node", str(HERE / "howto_shots.js"), args.base, tmp], check=True, cwd=HERE)
        for png in sorted(Path(tmp).glob("*.png")):
            im = Image.open(png).convert("RGB")
            dst = OUT / f"{png.stem}.webp"
            im.save(dst, "WEBP", quality=80, method=6)
            # 画面に出す大きさ（撮影は1.5倍なので割り戻す）
            sizes[png.stem] = [round(im.width / 1.5), round(im.height / 1.5)]
            print(f"{dst.name}: {im.width}x{im.height} {dst.stat().st_size // 1024}KB")
    (OUT / "shots.json").write_text(json.dumps(sizes, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
