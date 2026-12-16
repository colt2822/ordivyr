"""Build a Tower overlay for the existing drawing Board, without copying user data."""
from pathlib import Path
import argparse
import hashlib
import shutil
import subprocess


def build(shell, out):
    base = Path(__file__).resolve().parent
    board = base.parent / "ordivyr/board"
    for name, digest in {
        "server.py": "62325660f081725274aa9e1e83bf666fcd2efa59c69144a12ccd53f7698cb788",
        "static/index.html": "c2632c5290de7930e5000b0a768b5427ce6fac7bd13b808324ac40df18bb5d1f",
    }.items():
        if hashlib.sha256((shell / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected drawing Board version: {name}")
    out.mkdir()
    static = out / "static"
    static.mkdir()
    subprocess.run(["patch", "--batch", "--fuzz=0", "-o", out / "server.py",
                    shell / "server.py", base / "board_tower.patch"], check=True)
    shutil.copytree(board / "tower", out / "tower",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "http.py"))
    for name in ("tower.js", "tower.css", "visual.js"):
        shutil.copy2(board / "static" / name, static / name)
    page = (shell / "static/index.html").read_text()
    page = page.replace("</head>", '<link rel="stylesheet" href="/static/tower.css"></head>')
    page = page.replace("</body>", '<script src="/static/tower.js"></script>\n'
                        '<script src="/static/visual.js"></script></body>')
    (static / "index.html").write_text(page)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shell", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    build(args.shell, args.out)
