#!/usr/bin/env python3
"""Package a built CarPlay Full app folder into a static SPAppstore (Homebrew)
repository ready for Azure Static Web Apps.

Uses only the Python 3.9+ standard library.
"""
import argparse
import hashlib
import html
import io
import json
import os
import re
import shutil
import sys
import zipfile

INDEX_NAME = "spappstore.json"
META_NAME = "build-meta.json"
INDEX_MAX = 512 * 1024
PKG_MAX = 400 * 1024 * 1024
IHU_VALID = ("3.0", "3.1", "3.2")
SKIP_NAMES = {".git", ".ds_store", "thumbs.db", "__pycache__"}
STORED_EXTS = (".png", ".jpg", ".zip")
TEXT_LIMITS = {"name": 63, "version": 23, "summary": 199, "author": 47}
BAD_NAME_CHARS = set('\\:*?"<>|')

DEFAULT_SUMMARY = (
    "CarPlay in full view (748x856) with custom icon, pinch to zoom, and "
    "driver display map. Built automatically from upstream CarPlay Full. "
    "Uninstall Lysview first."
)


def fail(msg):
    sys.exit(f"ERROR: {msg}")


def read_conf(path):
    conf = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split(";", 1)[0]
            if "=" in line:
                k, v = line.split("=", 1)
                conf[k.strip()] = v.strip()
    return conf


def decode_manifest(raw):
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("latin-1")


def read_manifest_fields(text):
    def get(key):
        m = re.search(rf'^[ \t]*{re.escape(key)}[ \t]*=[ \t]*"?([^"\r\n;]*)"?', text, re.M)
        return m.group(1).strip() if m else ""

    pid_raw = get("PackageID")
    ver_raw = get("ApplicationVersion")
    if not pid_raw:
        fail("ManifestFile.ini is missing PackageID")
    if not re.fullmatch(r"\d+", ver_raw):
        fail(f"ManifestFile.ini has invalid ApplicationVersion: {ver_raw!r}")
    return {
        "PackageID": int(pid_raw, 0),
        "ApplicationName": get("ApplicationName"),
        "ApplicationVersion": int(ver_raw),
        "ViewProcessName": get("ViewProcessName"),
        "IconPath": get("IconPath"),
        "IconPathOTA": get("IconPathOTA"),
    }


def check_text_limits(entry):
    for field, limit in TEXT_LIMITS.items():
        val = entry.get(field, "")
        size = len(val.encode("utf-8"))
        if size > limit:
            fail(f"field {field!r} exceeds {limit} UTF-8 bytes ({size} bytes): {val!r}")


def check_zip_entry_name(name):
    if len(name.encode("utf-8")) > 180:
        fail(f"zip entry name exceeds 180 bytes: {name!r}")
    if any(ch in BAD_NAME_CHARS for ch in name):
        fail(f"zip entry contains invalid characters: {name!r}")
    parts = name.split("/")
    for part in parts:
        if not part or part == ".." or part.endswith((".", " ")):
            fail(f"zip entry has unsafe path component: {name!r}")


def build_zip_bytes(pkg_dir):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, allowZip64=False) as zf:
        for root, dirs, files in os.walk(pkg_dir):
            dirs[:] = sorted(d for d in dirs if d.lower() not in SKIP_NAMES)
            for fname in sorted(files):
                if fname.lower() in SKIP_NAMES:
                    continue
                full_path = os.path.join(root, fname)
                arc = os.path.relpath(full_path, pkg_dir).replace(os.sep, "/")
                check_zip_entry_name(arc)
                info = zipfile.ZipInfo(arc, (2026, 1, 1, 0, 0, 0))
                comp = zipfile.ZIP_STORED if fname.lower().endswith(STORED_EXTS) else zipfile.ZIP_DEFLATED
                with open(full_path, "rb") as fh:
                    zf.writestr(info, fh.read(), comp)
    return buf.getvalue()


def verify_site(out_dir):
    idx_path = os.path.join(out_dir, INDEX_NAME)
    idx_bytes = open(idx_path, "rb").read()
    if len(idx_bytes) > INDEX_MAX:
        fail(f"{INDEX_NAME} exceeds {INDEX_MAX} bytes ({len(idx_bytes)})")
    data = json.loads(idx_bytes.decode("utf-8"))
    if data.get("format") != 1 or not data.get("apps"):
        fail("invalid spappstore.json structure")

    meta_path = os.path.join(out_dir, META_NAME)
    meta = json.loads(open(meta_path, encoding="utf-8").read())
    if not isinstance(meta, dict) or "upstream_sha" not in meta:
        fail(f"invalid {META_NAME} structure")

    for entry in data["apps"]:
        for req in ("id", "name", "version", "versionCode", "url", "size", "sha256"):
            if req not in entry:
                fail(f"index entry missing {req!r}")
        check_text_limits(entry)
        pkg_path = os.path.join(out_dir, entry["url"])
        if not os.path.isfile(pkg_path):
            fail(f"package file missing: {pkg_path}")
        raw = open(pkg_path, "rb").read()
        if len(raw) != entry["size"] or len(raw) > PKG_MAX:
            fail(f"package size mismatch for {entry['url']}")
        sha = hashlib.sha256(raw).hexdigest()
        if sha != entry["sha256"]:
            fail(f"package sha256 mismatch for {entry['url']}")

        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = set()
            total_unpacked = 0
            for info in zf.infolist():
                if info.flag_bits & 1:
                    fail(f"encrypted zip entry not allowed: {info.filename}")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    fail(f"unsupported compression type in zip: {info.filename}")
                check_zip_entry_name(info.filename)
                total_unpacked += info.file_size
                names.add(info.filename)
            if total_unpacked > PKG_MAX:
                fail(f"unpacked package exceeds {PKG_MAX} bytes")
            if "ManifestFile.ini" not in names:
                fail("ManifestFile.ini missing at zip root")
            mf = read_manifest_fields(decode_manifest(zf.read("ManifestFile.ini")))
            if mf["PackageID"] != int(entry["id"], 0):
                fail("zip ManifestFile.ini PackageID does not match index id")
            if mf["ApplicationVersion"] != entry["versionCode"]:
                fail("zip ManifestFile.ini ApplicationVersion does not match versionCode")
            for key in ("ViewProcessName", "IconPath", "IconPathOTA"):
                if not mf[key] or mf[key] not in names:
                    fail(f"zip missing file referenced by {key}: {mf[key]!r}")


def write_index_html(out_dir, repo_name, entry, meta):
    esc = html.escape
    ihu_text = ", ".join(entry.get("ihu", IHU_VALID))
    upstream_sha = meta.get("upstream_sha", "")
    upstream_row = ""
    if upstream_sha:
        short_sha = upstream_sha[:7]
        upstream_row = (
            f"\n      <dt>Upstream Commit</dt>"
            f"<dd><code>{esc(meta.get('upstream_repo', ''))}@{esc(short_sha)}</code></dd>"
        )
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(repo_name)}</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 680px; margin: 48px auto; padding: 0 20px; background: #131315; color: #f2f2f5; line-height: 1.6; }}
    .card {{ background: #1f2026; border: 1px solid #30323c; border-radius: 12px; padding: 20px 24px; margin-top: 20px; }}
    code {{ background: #2a2c35; padding: 2px 6px; border-radius: 4px; font-size: 0.92em; word-break: break-all; }}
    a {{ color: #8c7cf6; }}
    dt {{ color: #a9a9b6; font-size: 0.85em; margin-top: 10px; }}
    dd {{ margin: 2px 0 0; }}
  </style>
</head>
<body>
  <h1>{esc(repo_name)}</h1>
  <p>SPAppstore (Volvo Sensus Homebrew) repository.</p>
  <div class="card">
    <strong>{esc(entry["name"])}</strong> &mdash; v{esc(entry["version"])}
    <p>{esc(entry["summary"])}</p>
    <dl>
      <dt>PackageID</dt><dd><code>{esc(entry["id"])}</code></dd>
      <dt>Version Code</dt><dd><code>{entry["versionCode"]}</code></dd>
      <dt>IHU Support</dt><dd><code>{esc(ihu_text)}</code></dd>{upstream_row}
      <dt>Size</dt><dd><code>{entry["size"]} bytes</code></dd>
      <dt>SHA-256</dt><dd><code>{esc(entry["sha256"])}</code></dd>
    </dl>
    <p>
      <a href="{INDEX_NAME}">{INDEX_NAME}</a> &middot;
      <a href="{META_NAME}">{META_NAME}</a> &middot;
      <a href="{esc(entry["url"])}">{esc(entry["url"])}</a>
    </p>
  </div>
</body>
</html>
"""
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(doc)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--app", default=".")
    ap.add_argument("--pkg", default=os.path.join("build", "pkg"))
    ap.add_argument("--out", default="site")
    ap.add_argument("--repo-name", default="Minwe Sensus Apps")
    ap.add_argument("--author", default="minwe")
    ap.add_argument("--summary", default=DEFAULT_SUMMARY)
    ap.add_argument("--ihu", default="3.0,3.1,3.2")
    ap.add_argument("--discoverable", action="store_true")
    ap.add_argument("--upstream-repo", default="nis057489/Sensus_Fullscreen_Carplay")
    ap.add_argument("--upstream-sha", default="")
    ap.add_argument("--icon-sha256", default="")
    ap.add_argument("--script-sha256", default="")
    args = ap.parse_args()

    ihu_list = [x.strip() for x in args.ihu.split(",") if x.strip()]
    if not ihu_list or any(x not in IHU_VALID for x in ihu_list):
        fail(f"invalid --ihu value: {args.ihu!r} (expected comma-separated values from {IHU_VALID})")

    conf_path = os.path.join(args.app, "app.conf")
    manifest_path = os.path.join(args.pkg, "ManifestFile.ini")
    if not os.path.isfile(conf_path):
        fail(f"app.conf not found: {conf_path}")
    if not os.path.isfile(manifest_path):
        fail(f"ManifestFile.ini not found: {manifest_path}")

    conf = read_conf(conf_path)
    mf = read_manifest_fields(decode_manifest(open(manifest_path, "rb").read()))
    conf_ver = int(conf["Version"])
    if mf["ApplicationVersion"] != conf_ver:
        fail(f"app.conf Version ({conf_ver}) != ManifestFile.ini ApplicationVersion ({mf['ApplicationVersion']})")

    for key in ("ViewProcessName", "IconPath", "IconPathOTA"):
        ref = mf[key]
        if not ref or not os.path.isfile(os.path.join(args.pkg, ref)):
            fail(f"package directory is missing {key} file: {ref!r}")

    pid_hex = f"0x{mf['PackageID']:08X}"
    version_name = conf["VersionName"]
    if not re.fullmatch(r"[A-Za-z0-9._+-]+", version_name):
        fail(f"VersionName contains unsafe filename characters: {version_name!r}")

    zip_bytes = build_zip_bytes(args.pkg)
    sha256 = hashlib.sha256(zip_bytes).hexdigest()
    pkg_rel = f"packages/{pid_hex}-{version_name}.zip"

    entry = {
        "id": pid_hex,
        "name": mf["ApplicationName"],
        "version": version_name,
        "versionCode": mf["ApplicationVersion"],
        "summary": args.summary,
        "author": args.author,
        "url": pkg_rel,
        "size": len(zip_bytes),
        "sha256": sha256,
        "ihu": ihu_list,
    }
    check_text_limits(entry)

    index = {
        "format": 1,
        "name": args.repo_name,
        "discoverable": bool(args.discoverable),
        "apps": [entry],
    }

    meta = {
        "upstream_repo": args.upstream_repo,
        "upstream_sha": args.upstream_sha,
        "icon_sha256": args.icon_sha256,
        "script_sha256": args.script_sha256,
        "version": version_name,
        "versionCode": mf["ApplicationVersion"],
    }

    if os.path.exists(args.out):
        shutil.rmtree(args.out)
    os.makedirs(os.path.join(args.out, "packages"), exist_ok=True)

    with open(os.path.join(args.out, pkg_rel), "wb") as fh:
        fh.write(zip_bytes)

    with open(os.path.join(args.out, INDEX_NAME), "w", encoding="utf-8") as fh:
        json.dump(index, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    with open(os.path.join(args.out, META_NAME), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
        fh.write("\n")

    swa_config = {
        "mimeTypes": {
            ".json": "application/json",
            ".zip": "application/zip",
            ".vbf": "application/octet-stream",
            ".png": "image/png",
        }
    }
    with open(os.path.join(args.out, "staticwebapp.config.json"), "w", encoding="utf-8") as fh:
        json.dump(swa_config, fh, indent=2)
        fh.write("\n")

    write_index_html(args.out, args.repo_name, entry, meta)
    verify_site(args.out)

    print(
        f"packed {pkg_rel} ({len(zip_bytes)} bytes, sha256={sha256[:12]}...) "
        f"version={version_name} (code {mf['ApplicationVersion']}) -> {args.out}/"
    )


if __name__ == "__main__":
    main()
