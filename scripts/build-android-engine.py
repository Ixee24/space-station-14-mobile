#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


UPSTREAM_RT_REPO = "https://github.com/space-wizards/RobustToolbox.git"
UPSTREAM_ENGINES_JSON = "https://github.com/SolomonNumb1/RobustToolbox/releases/download/android-engines/engines.json"
DEFAULT_MIN_VERSION = (298, 0, 0)
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=cwd, text=True, check=check)


def fetch_json(url: str) -> dict | list | None:
    headers = {"User-Agent": "SS14-Android-Engine-Builder"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    except Exception as e:
        print(f"Warning: failed to fetch {url}: {e}", file=sys.stderr)
        return None


def parse_semver(ver: str) -> tuple[int, int, int] | None:
    m = SEMVER_RE.match(ver.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def get_existing_versions(fork_engines_url: str | None) -> tuple[set[str], dict[str, dict]]:
    existing: set[str] = set()
    fork_engines: dict[str, dict] = {}

    upstream_data = fetch_json(UPSTREAM_ENGINES_JSON)
    if isinstance(upstream_data, dict) and isinstance(upstream_data.get("engines"), dict):
        existing.update(upstream_data["engines"].keys())

    if fork_engines_url:
        fork_data = fetch_json(fork_engines_url)
        if isinstance(fork_data, dict) and isinstance(fork_data.get("engines"), dict):
            fork_engines = fork_data["engines"]
            existing.update(fork_engines.keys())

    return existing, fork_engines


def discover_missing_versions(existing: set[str], min_version: tuple[int, int, int]) -> list[str]:
    proc = subprocess.run(
        ["git", "ls-remote", "--tags", "--refs", UPSTREAM_RT_REPO, "refs/tags/v*"],
        capture_output=True,
        text=True,
        check=True,
    )

    latest_by_major: dict[int, tuple[tuple[int, int, int], str]] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        tag = parts[1].removeprefix("refs/tags/")
        parsed = parse_semver(tag)
        if parsed is None or parsed < min_version:
            continue
        ver = tag.lstrip("v")
        major = parsed[0]
        prev = latest_by_major.get(major)
        if prev is None or parsed > prev[0]:
            latest_by_major[major] = (parsed, ver)

    candidates = [
        (parsed, ver)
        for parsed, ver in latest_by_major.values()
        if ver not in existing
    ]
    candidates.sort(key=lambda item: item[0])
    return [ver for _, ver in candidates]


def select_mobile_patch(repo_root: Path, major: int) -> Path:
    patches_dir = repo_root / "patches"
    exact = patches_dir / f"mobile-{major}.patch"
    if exact.is_file():
        return exact

    versioned: list[tuple[int, Path]] = []
    for path in patches_dir.glob("mobile-*.patch"):
        suffix = path.stem.removeprefix("mobile-")
        if suffix.isdigit() and int(suffix) <= major:
            versioned.append((int(suffix), path))

    if versioned:
        versioned.sort(key=lambda item: item[0], reverse=True)
        return versioned[0][1]

    return patches_dir / "mobile.patch"


def build_engine(version: str, repo_root: Path, out_dir: Path) -> Path:
    tag = version if version.startswith("v") else f"v{version}"
    clean_version = version.lstrip("v")
    parsed = parse_semver(clean_version)
    major = parsed[0] if parsed is not None else 298

    mobile_patch = select_mobile_patch(repo_root, major)
    lidgren_patch = repo_root / "patches" / "mobile-lidgren.patch"
    if not mobile_patch.is_file() or not lidgren_patch.is_file():
        raise FileNotFoundError(f"Missing {mobile_patch} or patches/mobile-lidgren.patch")

    print(f"Building {clean_version} using patch {mobile_patch.name}", flush=True)
    with tempfile.TemporaryDirectory(prefix=f"rt-{clean_version}-") as tmp:
        rt_dir = Path(tmp) / "RobustToolbox"
        run([
            "git", "clone", "--filter=blob:none", "--branch", tag,
            "--recurse-submodules", "--shallow-submodules",
            UPSTREAM_RT_REPO, str(rt_dir),
        ])

        run([
            "git", "-C", str(rt_dir), "apply",
            "--3way", "--ignore-whitespace", "--whitespace=nowarn", str(mobile_patch),
        ])
        lidgren_dir = rt_dir / "Lidgren.Network" / "Lidgren.Network"
        run([
            "git", "-C", str(lidgren_dir), "apply",
            "--ignore-whitespace", "--whitespace=nowarn", str(lidgren_patch),
        ])

        for cfg in rt_dir.rglob("nuget.config"):
            cfg.unlink()

        run([
            "dotnet", "build", "Robust.Client/Robust.Client.csproj",
            "-c", "Release",
            "-p:RobustAndroid=true",
            "-p:RestoreSources=https://api.nuget.org/v3/index.json",
        ], cwd=rt_dir)

        out_dir.mkdir(parents=True, exist_ok=True)
        out_zip = out_dir / f"Robust.Android.{clean_version}.zip"
        run([
            sys.executable, str(rt_dir / "Tools" / "Android" / "package-engine.py"),
            str(rt_dir), str(out_zip),
        ])
        return out_zip


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Android-patched RobustToolbox engine ZIPs.")
    parser.add_argument("--version", help="Specific RobustToolbox version to build (e.g. 298.0.1)")
    parser.add_argument("--auto", action="store_true", help="Discover and build missing RobustToolbox >= 298.0.0 tags")
    parser.add_argument("--out-dir", default="out/android-engines", help="Output directory for ZIPs and engines.json")
    parser.add_argument("--fork-manifest-url", help="Existing fork engines.json URL to merge with")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    out_dir = (repo_root / args.out_dir).resolve()

    existing, fork_engines = get_existing_versions(args.fork_manifest_url)

    if args.version:
        versions = [args.version.lstrip("v")]
        strict = True
    elif args.auto:
        versions = discover_missing_versions(existing, DEFAULT_MIN_VERSION)
        strict = False
    else:
        parser.error("Specify either --version or --auto")
        return 2

    if not versions:
        print("No new RobustToolbox engine versions to build.")
        return 0

    print(f"Target engine versions: {', '.join(versions)}")
    built: list[tuple[str, Path]] = []
    failed: list[str] = []

    for ver in versions:
        try:
            zip_path = build_engine(ver, repo_root, out_dir)
            built.append((ver, zip_path))
        except Exception as e:
            print(f"ERROR building {ver}: {e}", file=sys.stderr)
            failed.append(ver)
            if strict:
                return 1

    if not built:
        print("No engine packages were built.", file=sys.stderr)
        return 1 if strict else 0

    merged_engines = dict(fork_engines)
    for ver, zip_path in built:
        merged_engines[ver] = {
            "file": zip_path.name,
            "sha256": sha256_file(zip_path),
            "size": zip_path.stat().st_size,
        }

    manifest_path = out_dir / "engines.json"
    manifest_path.write_text(
        json.dumps({"engines": dict(sorted(merged_engines.items()))}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {manifest_path} ({len(merged_engines)} total entries)")
    if failed:
        print(f"Skipped failed versions: {', '.join(failed)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
