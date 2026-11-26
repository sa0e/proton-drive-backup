"""Download a proton-drive CLI release and verify it against Proton's release manifest.

Usage: fetch-cli.py VERSION ARCH DEST   (ARCH: amd64 or arm64)
"""
import hashlib
import json
import sys
import urllib.request

MANIFEST = "https://proton.me/download/drive/cli/version.json"
PLATFORMS = {"amd64": "linux/x64-musl", "arm64": "linux/arm64-musl"}

version, arch, dest = sys.argv[1:4]
platform = PLATFORMS.get(arch) or sys.exit(f"unsupported arch: {arch}")

with urllib.request.urlopen(MANIFEST, timeout=60) as r:
    releases = json.load(r)["Releases"]
if version == "latest":
    version = next(r["Version"] for r in releases if r.get("CategoryName") == "Stable")
entry = next((f for r in releases if r["Version"] == version for f in r["Files"]
              if f["Platform"] == platform), None)
if not entry:
    sys.exit(f"proton-drive {version} for {platform} is not in {MANIFEST}")

print(f"downloading proton-drive {version} ({platform})")
with urllib.request.urlopen(entry["Url"], timeout=600) as r:
    data = r.read()
digest = hashlib.sha512(data).hexdigest()
if digest != entry["Sha512CheckSum"].lower():
    sys.exit(f"checksum mismatch for {entry['Url']}")
with open(dest, "wb") as f:
    f.write(data)
print("checksum ok")
