#!/usr/bin/env python3
"""
fetch_orca.py: download and unpack the official OrcaSlicer AppImage for this
machine's CPU (aarch64 for a Raspberry Pi, x86_64 for a PC). Runs while the
Docker image is built.

Usage: fetch_orca.py <version or "latest"> <destination folder>

It asks GitHub's release API for the release, picks the Linux AppImage whose
name matches the CPU, downloads it, and extracts it (no FUSE needed), leaving
<destination>/AppRun ready to run. The AppImage is used unmodified; see the
README for OrcaSlicer's AGPL-3.0 license and source.
"""
import json
import os
import platform
import shutil
import subprocess
import sys
import urllib.request

REPO = "OrcaSlicer/OrcaSlicer"


def api(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "pislicer-build"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def main():
    version, dest = sys.argv[1], sys.argv[2]
    arch = {"aarch64": "aarch64", "arm64": "aarch64", "x86_64": "x86_64",
            "amd64": "x86_64"}[platform.machine().lower()]
    if version == "latest":
        rel = api(f"https://api.github.com/repos/{REPO}/releases/latest")
    else:
        rel = None
        for tag in (f"v{version}", f"V{version}", version):   # tag spelling has varied
            try:
                rel = api(f"https://api.github.com/repos/{REPO}/releases/tags/{tag}")
                break
            except Exception:
                continue
        if rel is None:
            sys.exit(f"OrcaSlicer release {version} not found")
    assets = [a for a in rel["assets"]
              if a["name"].endswith(".AppImage") and "Linux" in a["name"] and arch in a["name"]]
    # Prefer the Ubuntu 24.04 build (matches this image's base).
    assets.sort(key=lambda a: ("2404" not in a["name"], a["name"]))
    if not assets:
        sys.exit(f"No Linux {arch} AppImage in OrcaSlicer {rel['tag_name']}")
    asset = assets[0]
    print(f"Downloading {asset['name']} ({asset['size'] // 1_000_000} MB)", flush=True)
    os.makedirs("/tmp/orca", exist_ok=True)
    img = "/tmp/orca/OrcaSlicer.AppImage"
    with urllib.request.urlopen(asset["browser_download_url"], timeout=600) as r, open(img, "wb") as fh:
        shutil.copyfileobj(r, fh)
    os.chmod(img, 0o755)
    subprocess.run([img, "--appimage-extract"], cwd="/tmp/orca", check=True,
                   stdout=subprocess.DEVNULL)
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.move("/tmp/orca/squashfs-root", dest)
    os.remove(img)
    with open(os.path.join(dest, "PISLICER_ORCA_VERSION"), "w") as fh:
        fh.write(rel["tag_name"] + "\n" + asset["name"] + "\n" + rel["html_url"] + "\n")
    print(f"OrcaSlicer {rel['tag_name']} ready in {dest}")


if __name__ == "__main__":
    main()
