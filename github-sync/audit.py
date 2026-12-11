"""Deterministic GitHub drift auditor.

Grounded in:
- Tan et al. (Empirical Software Engineering, 2023/2024): detecting outdated
  references in repository documentation after renames or deletions.
- READU (2025/2026): inconsistency-driven README bug detection against live
  sources of truth (canonical repo metadata, commit timestamps, live URLs).

Usage:
  python3 github-sync/audit.py --user cameronspears
  python3 github-sync/audit.py --user cameronspears --local-profile github-sync/out
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def gh_json(endpoint: str) -> object:
    """Call GitHub API via `gh api` (authenticated) with plain HTTPS fallback."""
    try:
        out = subprocess.check_output(["gh", "api", endpoint], stderr=subprocess.DEVNULL, text=True)
        return json.loads(out)
    except Exception:
        url = f"https://api.github.com/{endpoint.lstrip('/')}"
        req = urllib.request.Request(url, headers={"User-Agent": "github-sync-audit"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))


def gh_raw_readme(user: str, repo: str) -> str:
    try:
        data = gh_json(f"repos/{user}/{repo}/readme")
        return base64.b64decode(data["content"]).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def http_status(url: str, timeout: int = 10) -> int:
    """Return HTTP status code (follows redirects; returns 0 on network error)."""
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers={"User-Agent": "github-sync-audit"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            if method == "HEAD" and exc.code in (403, 405):
                continue
            return exc.code
        except Exception:
            return 0
    return 0


def parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def audit(user: str, local_profile: Path | None = None, check_http: bool = True) -> dict:
    repos_raw = gh_json(f"users/{user}/repos?per_page=100&type=owner&sort=pushed")
    public_repos = [
        r for r in repos_raw
        if not r.get("private") and not r.get("fork") and not r.get("archived")
    ]
    repo_map = {r["name"].lower(): r for r in public_repos}

    # Load profile README (either live from GitHub or a locally built candidate)
    if local_profile:
        profile_readme = (local_profile / "README.md").read_text(encoding="utf-8")
        profile_source = str(local_profile)
    else:
        profile_readme = gh_raw_readme(user, user)
        profile_source = f"github.com/{user}/{user}"

    issues: list[dict] = []

    # 1. Renamed / dead GitHub repo links inside the profile README (Tan et al. reference check)
    gh_links = sorted(set(re.findall(rf"https://github\.com/{re.escape(user)}/([\w.-]+)", profile_readme, re.I)))
    for ref in gh_links:
        ref_clean = ref.rstrip(".)],")
        if ref_clean.lower() not in repo_map:
            # Check if GitHub redirects it (renamed repo) or 404s
            canonical = None
            try:
                resolved = gh_json(f"repos/{user}/{ref_clean}")
                if isinstance(resolved, dict) and resolved.get("name"):
                    canonical = resolved["name"]
            except Exception:
                canonical = None
            if canonical and canonical.lower() != ref_clean.lower():
                issues.append({
                    "severity": "high",
                    "kind": "renamed_repo_ref",
                    "target": f"{user}/README.md",
                    "detail": f"Links to renamed repo '{ref_clean}' (now '{canonical}')",
                })
            else:
                issues.append({
                    "severity": "high",
                    "kind": "dead_repo_ref",
                    "target": f"{user}/README.md",
                    "detail": f"Links to missing/private repo '{ref_clean}'",
                })

    # 2. Missing / broken images in profile README
    img_srcs = re.findall(r'<img[^>]+src="([^"]+)"', profile_readme) + re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", profile_readme)
    for src in img_srcs:
        if src.startswith("http"):
            if check_http:
                code = http_status(src)
                if code != 200:
                    issues.append({
                        "severity": "high",
                        "kind": "broken_image",
                        "target": f"{user}/README.md",
                        "detail": f"Image URL returned HTTP {code}: {src}",
                    })
        else:
            rel = src.lstrip("./")
            if local_profile:
                if not (local_profile / rel).exists():
                    issues.append({
                        "severity": "high",
                        "kind": "missing_image",
                        "target": f"{user}/README.md",
                        "detail": f"Local image missing: {rel}",
                    })
            else:
                if check_http:
                    raw_url = f"https://raw.githubusercontent.com/{user}/{user}/HEAD/{rel}"
                    code = http_status(raw_url)
                    if code != 200:
                        issues.append({
                            "severity": "high",
                            "kind": "broken_image",
                            "target": f"{user}/README.md",
                            "detail": f"Profile image returned HTTP {code}: {rel}",
                        })

    # 3. Unlisted public repos (public non-fork repos with a description not mentioned in profile README)
    profile_lower = profile_readme.lower()
    unlisted = []
    for r in public_repos:
        name = r["name"]
        if name.lower() == user.lower():
            continue
        if not r.get("description"):
            issues.append({
                "severity": "medium",
                "kind": "missing_description",
                "target": name,
                "detail": "Public repo has no GitHub About description",
            })
            continue
        if f"/{name.lower()}" not in profile_lower:
            unlisted.append(name)
            issues.append({
                "severity": "medium",
                "kind": "unlisted_repo",
                "target": name,
                "detail": f"Public repo '{name}' is missing from your GitHub profile README",
            })

    # 4. Code-vs-README lag across public repos (READU commit filter)
    lagging_repos = []
    for r in public_repos:
        name = r["name"]
        if name.lower() == user.lower():
            continue
        pushed = parse_iso(r.get("pushed_at", ""))
        try:
            commits = gh_json(f"repos/{user}/{name}/commits?path=README.md&per_page=1")
            readme_dt = parse_iso(commits[0]["commit"]["committer"]["date"]) if commits else None
        except Exception:
            readme_dt = None
        if pushed and readme_dt:
            lag_days = (pushed - readme_dt).days
            if lag_days >= 7:
                lagging_repos.append((name, lag_days))
                issues.append({
                    "severity": "low",
                    "kind": "readme_lag",
                    "target": name,
                    "detail": f"Code pushed {lag_days} days after README.md was last updated",
                })

    # 5. Profile automation check (does cameronspears/cameronspears have a sync workflow?)
    has_sync_workflow = False
    if local_profile and (local_profile / ".github/workflows/sync-github.yml").exists():
        has_sync_workflow = True
    else:
        try:
            wfs = gh_json(f"repos/{user}/{user}/contents/.github/workflows")
            if isinstance(wfs, list) and any("sync" in w.get("name", "").lower() for w in wfs):
                has_sync_workflow = True
        except Exception:
            has_sync_workflow = False
    if not has_sync_workflow:
        issues.append({
            "severity": "high",
            "kind": "no_automation",
            "target": f"{user}/{user}",
            "detail": "Profile repo has no automated sync workflow",
        })

    # Compute transparent Freshness Score (0–100)
    weights = {"high": 12, "medium": 5, "low": 2}
    penalty = sum(weights[i["severity"]] for i in issues)
    score = max(0, 100 - penalty)

    return {
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "user": user,
        "profile_source": profile_source,
        "public_repos": len(public_repos),
        "profile_images": len(img_srcs),
        "freshness_score": score,
        "counts": {
            "high": sum(1 for i in issues if i["severity"] == "high"),
            "medium": sum(1 for i in issues if i["severity"] == "medium"),
            "low": sum(1 for i in issues if i["severity"] == "low"),
            "total": len(issues),
        },
        "issues": issues,
    }


def print_report(rep: dict) -> None:
    print(f"GitHub Freshness Score: {rep['freshness_score']}/100  ({rep['profile_source']})")
    print(
        f"Public repos: {rep['public_repos']}  |  Profile images: {rep['profile_images']}  |  "
        f"Issues: {rep['counts']['total']} "
        f"(high={rep['counts']['high']}, medium={rep['counts']['medium']}, low={rep['counts']['low']})"
    )
    if rep["issues"]:
        print("-" * 72)
        for item in rep["issues"]:
            print(f"[{item['severity'].upper():6s}] {item['target']:24s} {item['detail']}")


def main() -> None:
    p = argparse.ArgumentParser(description="Audit GitHub profile & repos for drift.")
    p.add_argument("--user", default="cameronspears")
    p.add_argument("--local-profile", type=Path, default=None)
    p.add_argument("--no-http", action="store_true")
    p.add_argument("--json-out", type=Path, default=None)
    args = p.parse_args()

    rep = audit(args.user, args.local_profile, check_http=not args.no_http)
    print_report(rep)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(rep, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
