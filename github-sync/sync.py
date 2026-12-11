"""Self-updating GitHub profile & screenshot sync engine.

Builds a fresh GitHub profile README + 3:2 Retina screenshots from:
1. `github-sync/manifest.json` (your curated sections + screenshot recipes)
2. Live GitHub API (canonical repo names, live URLs, descriptions, new repos)
3. Live apps (`web/tools/shot.mjs`) or each repo's own latest README image

Every image passes through Wang et al. (2004) SSIM perceptual gating before
replacing an existing file, so sub-pixel anti-aliasing noise never churns git.

Usage:
  python3 github-sync/sync.py                  # Dry run into github-sync/out/
  python3 github-sync/sync.py --skip-shots     # Fast metadata/README rebuild only
  python3 github-sync/sync.py --out /path/dir  # Write directly to a local clone of cameronspears
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SHOT_SCRIPT = ROOT / "shot.mjs"
SKIP_IMG = re.compile(r"shields\.io|badge|vercel\.com/button|/actions/workflows/", re.I)

sys.path.insert(0, str(ROOT))
import ssim  # noqa: E402


def gh_json(endpoint: str) -> object:
    try:
        out = subprocess.check_output(["gh", "api", endpoint], stderr=subprocess.DEVNULL, text=True)
        return json.loads(out)
    except Exception:
        url = f"https://api.github.com/{endpoint.lstrip('/')}"
        req = urllib.request.Request(url, headers={"User-Agent": "github-sync"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))


def download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "github-sync"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        dest.write_bytes(resp.read())


def first_readme_image(user: str, repo: str) -> str | None:
    try:
        data = gh_json(f"repos/{user}/{repo}/readme")
        txt = base64.b64decode(data["content"]).decode("utf-8", errors="ignore")
    except Exception:
        return None
    urls: list[str] = []
    for m in re.finditer(r'<img[^>]+src="([^"]+)"', txt):
        urls.append(m.group(1))
    for m in re.finditer(r"!\[[^\]]*\]\(([^)\s]+)", txt):
        urls.append(m.group(1))
    for u in urls:
        if SKIP_IMG.search(u):
            continue
        if u.startswith("http"):
            return u
        return f"https://raw.githubusercontent.com/{user}/{repo}/HEAD/{u.lstrip('./')}"
    return None


def normalize_to_card_jpg(src: Path, dest: Path, width: int = 1200, height: int = 800) -> None:
    """Fit any image to a clean 3:2 1200x800 JPEG for crisp GitHub Retina cards.

    Images close to 3:2 (aspect 1.35..1.65) fill the frame cleanly; wider or taller
    images (charts, mobile screenshots) fit whole on their own edge colour so text
    and axes are never clipped.
    """
    w, h = map(
        int,
        subprocess.check_output(
            ["magick", "identify", "-format", "%w %h", f"{src}[0]"], text=True
        ).split(),
    )
    aspect = w / max(h, 1)
    if 1.35 <= aspect <= 1.65:
        cmd = [
            "magick",
            f"{src}[0]",
            "-auto-orient",
            "-resize",
            f"{width}x{height}^",
            "-gravity",
            "center",
            "-extent",
            f"{width}x{height}",
            "-strip",
            "-quality",
            "86",
            str(dest),
        ]
    else:
        bg = subprocess.check_output(
            ["magick", f"{src}[0]", "-format", "%[pixel:p{1,1}]", "info:"], text=True
        ).strip()
        cmd = [
            "magick",
            f"{src}[0]",
            "-auto-orient",
            "-resize",
            f"{width}x{height}",
            "-background",
            bg,
            "-flatten",
            "-gravity",
            "center",
            "-extent",
            f"{width}x{height}",
            "-strip",
            "-quality",
            "86",
            str(dest),
        ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def fetch_current_profile_image(user: str, item_id: str, dest: Path) -> bool:
    url = f"https://raw.githubusercontent.com/{user}/{user}/HEAD/img/{item_id}.jpg"
    try:
        download(url, dest)
        return True
    except Exception:
        return False


def capture_or_fetch_image(
    user: str,
    item: dict,
    out_img: Path,
    baseline_dir: Path,
    threshold: float,
    skip_shots: bool,
) -> dict:
    """Refresh one card image, gated by SSIM against the live profile's existing image."""
    spec = item.get("image") or {}
    item_id = item["id"]
    baseline_img = baseline_dir / f"{item_id}.jpg"
    has_baseline = baseline_img.exists() or fetch_current_profile_image(user, item_id, baseline_img)

    with tempfile.TemporaryDirectory(prefix=f"sync-{item_id}-") as tmp:
        tmp_path = Path(tmp)
        raw_file = tmp_path / "raw.png"
        candidate_jpg = tmp_path / "candidate.jpg"

        source_desc = ""
        captured = False

        if "shot" in spec and not skip_shots and SHOT_SCRIPT.exists():
            try:
                subprocess.run(
                    ["node", str(SHOT_SCRIPT), json.dumps(spec["shot"]), str(raw_file)],
                    check=True,
                    timeout=90,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                source_desc = f"live shot ({spec['shot']['url']})"
                captured = True
            except Exception as exc:
                source_desc = f"shot failed ({exc}); kept baseline"
        elif spec.get("readme_img") and item.get("repo"):
            img_url = first_readme_image(user, item["repo"])
            if img_url:
                try:
                    download(img_url, raw_file)
                    source_desc = f"repo README ({item['repo']})"
                    captured = True
                except Exception as exc:
                    source_desc = f"readme img failed ({exc}); kept baseline"

        if not captured:
            if has_baseline:
                if baseline_img.resolve() != out_img.resolve():
                    shutil.copy(baseline_img, out_img)
                return {"id": item_id, "status": "kept_baseline", "ssim": 1.0, "source": source_desc or "skipped"}
            return {"id": item_id, "status": "missing", "ssim": 0.0, "source": source_desc}

        normalize_to_card_jpg(raw_file, candidate_jpg)
        if has_baseline:
            changed, score, reason = ssim.should_update(baseline_img, candidate_jpg, threshold)
            if changed:
                shutil.copy(candidate_jpg, out_img)
                return {"id": item_id, "status": "updated", "ssim": round(score, 4), "reason": reason, "source": source_desc}
            if baseline_img.resolve() != out_img.resolve():
                shutil.copy(baseline_img, out_img)
            return {"id": item_id, "status": "unchanged_ssim", "ssim": round(score, 4), "reason": reason, "source": source_desc}

        shutil.copy(candidate_jpg, out_img)
        return {"id": item_id, "status": "created", "ssim": 0.0, "reason": "new image", "source": source_desc}


def render_table(items: list[dict], cols: int, repos: dict[str, dict], user: str, compact: bool = False) -> str:
    width = "50%" if cols == 2 else "33%"
    rows = ["<table>"]
    for i in range(0, len(items), cols):
        rows.append("<tr>")
        for item in items[i : i + cols]:
            repo_name = item.get("repo")
            repo = repos.get(repo_name, {}) if repo_name else {}
            code_url = repo.get("html_url") or (f"https://github.com/{user}/{repo_name}" if repo_name else "")
            live_url = item.get("url") or repo.get("homepage") or ""
            primary_href = live_url or code_url
            title_href = code_url or live_url
            title = item.get("title") or repo.get("name") or item["id"]
            blurb = item.get("blurb") or repo.get("description") or ""
            alt = item.get("alt") or title

            cell = [
                f'<td width="{width}" valign="top">',
                f'<a href="{primary_href}"><img src="img/{item["id"]}.jpg" alt="{alt}"></a>',
                f'<br><b><a href="{title_href}">{title}</a></b><br>',
            ]
            if compact:
                try_label = item.get("try_label")
                suffix = f' <a href="{live_url}">{try_label}</a>' if (live_url and try_label) else ""
                cell.append(f"{blurb}{suffix}")
            else:
                cell.append(blurb)
                links = item.get("links")
                if not links:
                    links = []
                    if live_url:
                        links.append([item.get("try_label", "Try it"), live_url])
                    if code_url:
                        links.append([item.get("code_label", "Code"), code_url])
                link_html = " · ".join(f'<a href="{href}">{label}</a>' for label, href in links)
                if link_html:
                    cell.append(f"<br>{link_html}")
            cell.append("</td>")
            rows.append("\n".join(cell))
        rows.append("</tr>")
    rows.append("</table>")
    return "\n".join(rows)


def build_profile(
    manifest_path: Path,
    out_dir: Path,
    skip_shots: bool = False,
    baseline_dir: Path | None = None,
) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    user = manifest["user"]
    threshold = float(manifest.get("ssim_threshold", ssim.DEFAULT_THRESHOLD))

    repos_raw = gh_json(f"users/{user}/repos?per_page=100&type=owner&sort=pushed")
    repos = {
        r["name"]: r
        for r in repos_raw
        if not r.get("private") and not r.get("fork") and not r.get("archived")
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    img_dir = out_dir / "img"
    img_dir.mkdir(parents=True, exist_ok=True)
    if baseline_dir is None:
        baseline_dir = out_dir / ".baseline-img"
    baseline_dir.mkdir(parents=True, exist_ok=True)

    # Refresh images with SSIM gating
    image_results = []
    for section in ("start_here", "more"):
        for item in manifest[section]:
            res = capture_or_fetch_image(
                user=user,
                item=item,
                out_img=img_dir / f"{item['id']}.jpg",
                baseline_dir=baseline_dir,
                threshold=threshold,
                skip_shots=skip_shots,
            )
            image_results.append(res)

    # Track every repo already featured so new public repos auto-appear under "Also"
    covered: set[str] = set(manifest.get("ignore_in_also", []))
    for section in ("start_here", "more"):
        for item in manifest[section]:
            if item.get("repo"):
                covered.add(item["repo"])
    covered.update(manifest.get("small_packages", []))

    # Build Markdown sections
    lines: list[str] = list(manifest["intro"])
    lines += ["", "#### Start here", "", render_table(manifest["start_here"], 2, repos, user, compact=False)]
    lines += ["", "#### More I've made", "", render_table(manifest["more"], 3, repos, user, compact=True)]

    # Small packages table (pulls live descriptions & homepages straight from GitHub)
    lines += [
        "",
        "#### Small packages",
        "",
        "Tested tools I pulled out of my own projects. Each has a demo you can try in the browser.",
        "",
        "| Package | What it does | Try it |",
        "| --- | --- | --- |",
    ]
    for pkg in manifest.get("small_packages", []):
        r = repos.get(pkg, {})
        desc = r.get("description") or ""
        home = r.get("homepage") or ""
        try_cell = f"[Demo]({home})" if home else ""
        lines.append(f"| [{pkg}](https://github.com/{user}/{pkg}) | {desc} | {try_cell} |")

    # Auto-discovered public repos not yet in the tables above
    also_repos = [
        r for name, r in repos.items()
        if name not in covered and r.get("description")
    ]
    if also_repos:
        lines += ["", "#### Also", ""]
        for r in also_repos:
            desc = r["description"].strip().rstrip(".")
            lines.append(f"- **[{r['name']}]({r['html_url']})** — {desc}.")

    readme_text = "\n".join(lines).rstrip() + "\n"
    (out_dir / "README.md").write_text(readme_text, encoding="utf-8")

    # Copy workflow template into out_dir so local verification sees the complete repo state
    wf_src = ROOT / "workflows/sync-github.yml"
    if wf_src.exists():
        wf_dest = out_dir / ".github/workflows/sync-github.yml"
        wf_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(wf_src, wf_dest)

    report = {
        "user": user,
        "ssim_threshold": threshold,
        "repos_discovered": len(repos),
        "auto_added_to_also": [r["name"] for r in also_repos],
        "images": image_results,
        "summary": {
            "updated": sum(1 for r in image_results if r["status"] == "updated"),
            "created": sum(1 for r in image_results if r["status"] == "created"),
            "unchanged_ssim": sum(1 for r in image_results if r["status"] == "unchanged_ssim"),
            "kept_baseline": sum(1 for r in image_results if r["status"] == "kept_baseline"),
        },
    }
    (out_dir / "sync-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    p = argparse.ArgumentParser(description="Build an always-up-to-date GitHub profile.")
    p.add_argument("--manifest", type=Path, default=ROOT / "manifest.json")
    p.add_argument("--out", type=Path, default=ROOT / "out")
    p.add_argument("--baseline-dir", type=Path, default=None)
    p.add_argument("--skip-shots", action="store_true")
    args = p.parse_args()

    rep = build_profile(args.manifest, args.out, skip_shots=args.skip_shots, baseline_dir=args.baseline_dir)
    print(f"Built profile into {args.out}")
    print(f"Auto-added public repos: {', '.join(rep['auto_added_to_also']) or 'none'}")
    print(f"Images: {rep['summary']}")
    for img in rep["images"]:
        print(f"  {img['id']:22s} {img['status']:15s} SSIM={img['ssim']:<6} {img.get('source', '')}")


if __name__ == "__main__":
    main()
