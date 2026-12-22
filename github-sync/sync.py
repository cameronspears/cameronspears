"""Build the GitHub profile from the projects selected in manifest.json."""

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def build_profile(manifest_path: Path, out_dir: Path) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    blocks = list(manifest["intro"])
    for item in manifest["featured"]:
        blocks.append(f"**[{item['title']}]({item['url']})** {item['blurb']}")
    blocks.append(manifest["footer"])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "README.md").write_text("\n\n".join(blocks) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=ROOT / "manifest.json")
    parser.add_argument("--out", type=Path, default=ROOT / "out")
    args = parser.parse_args()
    build_profile(args.manifest, args.out)


if __name__ == "__main__":
    main()
