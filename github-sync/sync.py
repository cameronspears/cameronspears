"""Self-updating GitHub profile sync engine (pure Python 3 stdlib, zero dependencies).

Builds a clean, text-only GitHub profile README from:
1. `github-sync/manifest.json` (your curated sections and blurbs)
2. Live GitHub API (canonical repo names, live URLs, descriptions, new repos)

Usage:
  python3 github-sync/sync.py            # Dry run into github-sync/out/
  python3 github-sync/sync.py --out .    # Write directly to a profile repo checkout
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def gh_json(endpoint: str) -> object:
    try:
        out = subprocess.check_output(["gh", "api", endpoint], stderr=subprocess.DEVNULL, text=True)
        return json.loads(out)
    except Exception:
        url = f"https://api.github.com/{endpoint.lstrip('/')}"
        req = urllib.request.Request(url, headers={"User-Agent": "github-sync"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))


def render_list(items: list[dict], repos: dict[str, dict], user: str) -> list[str]:
    lines: list[str] = []
    for item in items:
        repo_name = item.get("repo")
        repo = repos.get(repo_name, {}) if repo_name else {}
        code_url = repo.get("html_url") or (f"https://github.com/{user}/{repo_name}" if repo_name else "")
        live_url = item.get("url") or repo.get("homepage") or ""
        title_href = code_url or live_url
        title = item.get("title") or repo.get("name") or item["id"]
        blurb = item.get("blurb") or repo.get("description") or ""

        links = item.get("links")
        if not links:
            links = []
            if live_url:
                links.append([item.get("try_label", "Try it"), live_url])
            if code_url and code_url != title_href:
                links.append([item.get("code_label", "Code"), code_url])
            elif code_url and item.get("code_label"):
                links.append([item["code_label"], code_url])

        suffix = " · ".join(f"[{label}]({href})" for label, href in links)
        tail = f" ({suffix})" if suffix else ""
        lines.append(f"- **[{title}]({title_href})** — {blurb}{tail}")
    return lines


def build_profile(manifest_path: Path, out_dir: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    user = manifest["user"]

    repos_raw = gh_json(f"users/{user}/repos?per_page=100&type=owner&sort=pushed")
    repos = {
        r["name"]: r
        for r in repos_raw
        if not r.get("private") and not r.get("fork") and not r.get("archived")
    }

    covered: set[str] = set(manifest.get("ignore_in_also", []))
    for section in ("start_here", "more"):
        for item in manifest[section]:
            if item.get("repo"):
                covered.add(item["repo"])
    covered.update(manifest.get("small_packages", []))

    lines: list[str] = list(manifest["intro"])
    lines += ["", "#### Start here", ""] + render_list(manifest["start_here"], repos, user)
    lines += ["", "#### More I've made", ""] + render_list(manifest["more"], repos, user)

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

    also_repos = [
        r for name, r in repos.items()
        if name not in covered and r.get("description")
    ]
    if also_repos:
        lines += ["", "#### Also", ""]
        for r in also_repos:
            desc = r["description"].strip().rstrip(".")
            lines.append(f"- **[{r['name']}]({r['html_url']})** — {desc}.")

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "README.md").write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    wf_src = ROOT / "workflows/sync-github.yml"
    if wf_src.exists():
        wf_dest = out_dir / ".github/workflows/sync-github.yml"
        wf_dest.parent.mkdir(parents=True, exist_ok=True)
        if wf_src.resolve() != wf_dest.resolve():
            shutil.copy(wf_src, wf_dest)

    return {
        "user": user,
        "repos_discovered": len(repos),
        "auto_added_to_also": [r["name"] for r in also_repos],
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Build an always-up-to-date GitHub profile.")
    p.add_argument("--manifest", type=Path, default=ROOT / "manifest.json")
    p.add_argument("--out", type=Path, default=ROOT / "out")
    args = p.parse_args()

    rep = build_profile(args.manifest, args.out)
    print(f"Built profile into {args.out}")
    print(f"Repos discovered: {rep['repos_discovered']}  |  Auto-added: {', '.join(rep['auto_added_to_also']) or 'none'}")


if __name__ == "__main__":
    main()
