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
ICON_MAX = 1 << 20
MAX_OLD = 12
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


def is_valid_png(data):
    return data[:8] == b"\x89PNG\r\n\x1a\n" and 8 < len(data) <= ICON_MAX


def find_icon_bytes(explicit_path, app_dir, pkg_dir):
    if explicit_path:
        if not os.path.isfile(explicit_path):
            fail(f"--icon file not found: {explicit_path}")
        with open(explicit_path, "rb") as fh:
            data = fh.read()
        if not is_valid_png(data):
            fail(f"--icon must be a PNG of {ICON_MAX} bytes at most: {explicit_path}")
        return data
    for cand in (
        os.path.join(app_dir, "icon.png"),
        os.path.join(pkg_dir, "tile_icon.png"),
        os.path.join(pkg_dir, "icon.png"),
    ):
        if os.path.isfile(cand):
            with open(cand, "rb") as fh:
                data = fh.read()
            if is_valid_png(data):
                return data
    return None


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
        m = re.search(rf'^[ \t]*{re.escape(key)}[ \t]*=[ \t]*"?([^"\r\n;]*)"?', text, re.M | re.I)
        return m.group(1).strip() if m else ""

    pid_raw = get("PackageID")
    ver_raw = get("ApplicationVersion")
    if not pid_raw:
        raise ValueError("ManifestFile.ini is missing PackageID")
    try:
        pid = int(pid_raw, 0)
    except ValueError as exc:
        raise ValueError(f"ManifestFile.ini has invalid PackageID: {pid_raw!r}") from exc
    if not re.fullmatch(r"\d+", ver_raw):
        raise ValueError(f"ManifestFile.ini has invalid ApplicationVersion: {ver_raw!r}")
    return {
        "PackageID": pid,
        "ApplicationName": get("ApplicationName"),
        "ApplicationVersion": int(ver_raw),
        "ViewProcessName": get("ViewProcessName"),
        "IconPath": get("IconPath"),
        "IconPathOTA": get("IconPathOTA"),
        "BuildVersion": get("BuildVersion"),
    }


def check_text_limits(entry):
    for field, limit in TEXT_LIMITS.items():
        val = entry.get(field, "")
        size = len(val.encode("utf-8"))
        if size > limit:
            fail(f"field {field!r} exceeds {limit} UTF-8 bytes ({size} bytes): {val!r}")


def check_zip_entry_name(name):
    if len(name.encode("utf-8")) > 180:
        raise ValueError(f"zip entry name exceeds 180 bytes: {name!r}")
    if name.startswith("/") or re.search(r"[\x00-\x1f]", name) or any(ch in BAD_NAME_CHARS for ch in name):
        raise ValueError(f"zip entry contains invalid characters: {name!r}")
    parts = name.rstrip("/").split("/")
    for part in parts:
        if not part or part in (".", "..") or part.endswith((".", " ")):
            raise ValueError(f"zip entry has unsafe path component: {name!r}")


def validate_zip_bytes(raw, expected_pid, expected_ver_code=None):
    if not raw or len(raw) > PKG_MAX:
        raise ValueError(f"package size out of range: {len(raw)} bytes")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("package is not a valid zip archive") from exc
    with zf:
        infos = zf.infolist()
        if not infos or len(infos) >= 0xFFFF:
            raise ValueError("package is empty or exceeds maximum entry count")
        total_unpacked = 0
        for info in infos:
            if info.flag_bits & 1:
                raise ValueError(f"encrypted zip entry not allowed: {info.filename}")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise ValueError(f"unsupported compression type in zip: {info.filename}")
            check_zip_entry_name(info.filename)
            total_unpacked += info.file_size
        if total_unpacked > PKG_MAX:
            raise ValueError(f"unpacked package exceeds {PKG_MAX} bytes")
        lower = {i.filename.lower(): i.filename for i in infos if not i.is_dir()}
        if "manifestfile.ini" not in lower:
            raise ValueError("ManifestFile.ini missing at zip root")
        mf = read_manifest_fields(decode_manifest(zf.read(lower["manifestfile.ini"])))
        if mf["PackageID"] != expected_pid:
            raise ValueError(
                f"zip ManifestFile.ini PackageID (0x{mf['PackageID']:08X}) "
                f"does not match expected 0x{expected_pid:08X}"
            )
        if expected_ver_code is not None and mf["ApplicationVersion"] != expected_ver_code:
            raise ValueError(
                f"zip ManifestFile.ini ApplicationVersion ({mf['ApplicationVersion']}) "
                f"does not match expected {expected_ver_code}"
            )
        for key in ("ViewProcessName", "IconPath", "IconPathOTA"):
            if not mf[key] or mf[key].lower() not in lower:
                raise ValueError(f"zip missing file referenced by {key}: {mf[key]!r}")
        return mf


def extract_old_version_label(filename, mf):
    m = re.fullmatch(r"0x[0-9A-Fa-f]{8}-([A-Za-z0-9._+-]+)\.zip", filename, re.I)
    if m:
        label = m.group(1)
    else:
        bv = mf.get("BuildVersion", "").lstrip("vV")
        if bv and re.fullmatch(r"[A-Za-z0-9._+-]+", bv):
            label = bv
        else:
            label = str(mf["ApplicationVersion"])
    size = len(label.encode("utf-8"))
    if size > TEXT_LIMITS["version"]:
        raise ValueError(
            f"version label exceeds {TEXT_LIMITS['version']} UTF-8 bytes ({size} bytes): {label!r}"
        )
    return label


def collect_old_versions(old_dir, pid, pid_hex, current_code, current_url, ihu_list, max_old):
    if not old_dir or max_old <= 0 or not os.path.isdir(old_dir):
        return []
    candidates = []
    seen_codes = set()
    seen_urls = {current_url}
    for root, dirs, files in os.walk(old_dir):
        dirs[:] = sorted(dirs)
        for fname in sorted(files):
            if not fname.lower().endswith(".zip"):
                continue
            full_path = os.path.join(root, fname)
            try:
                with open(full_path, "rb") as fh:
                    raw = fh.read()
                mf = validate_zip_bytes(raw, expected_pid=pid)
            except (OSError, ValueError) as exc:
                print(f"WARN: skipping old package {full_path}: {exc}", file=sys.stderr)
                continue
            vcode = mf["ApplicationVersion"]
            if vcode <= 0 or vcode >= current_code:
                continue
            try:
                ver_label = extract_old_version_label(fname, mf)
            except ValueError as exc:
                print(f"WARN: skipping old package {full_path}: {exc}", file=sys.stderr)
                continue
            rel_url = f"packages/{pid_hex}-{ver_label}.zip"
            if vcode in seen_codes or rel_url in seen_urls:
                continue
            seen_codes.add(vcode)
            seen_urls.add(rel_url)
            candidates.append({
                "entry": {
                    "version": ver_label,
                    "versionCode": vcode,
                    "url": rel_url,
                    "size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "ihu": list(ihu_list),
                },
                "bytes": raw,
            })
    candidates.sort(key=lambda item: -item["entry"]["versionCode"])
    return candidates[:max_old]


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
        pid = int(entry["id"], 0)
        validate_zip_bytes(raw, pid, entry["versionCode"])

        if "icon" in entry:
            icon_rel = entry["icon"]
            if (
                not isinstance(icon_rel, str)
                or not icon_rel
                or "://" in icon_rel
                or icon_rel.startswith("/")
                or ".." in icon_rel.split("/")
            ):
                fail(f"invalid icon path in index: {icon_rel!r}")
            icon_path = os.path.join(out_dir, icon_rel)
            if not os.path.isfile(icon_path):
                fail(f"icon file missing: {icon_path}")
            if not is_valid_png(open(icon_path, "rb").read()):
                fail(f"icon file is not a valid PNG <= {ICON_MAX} bytes: {icon_path}")

        if "versions" in entry:
            versions = entry["versions"]
            if not isinstance(versions, list) or not versions or len(versions) > MAX_OLD:
                fail(f"invalid versions list for {entry['id']}")
            seen_urls = {entry["url"]}
            prev_code = entry["versionCode"]
            for v in versions:
                if not isinstance(v, dict):
                    fail("older version entry must be a JSON object")
                for req in ("version", "versionCode", "url", "size", "sha256"):
                    if req not in v:
                        fail(f"older version entry missing {req!r}")
                if not isinstance(v["version"], str) or len(v["version"].encode("utf-8")) > TEXT_LIMITS["version"]:
                    fail(f"older version label invalid or too long: {v['version']!r}")
                vcode = v["versionCode"]
                if not isinstance(vcode, int) or isinstance(vcode, bool) or not (0 < vcode < prev_code):
                    fail(f"older versionCode must be strictly descending below {prev_code}: {vcode!r}")
                if v["url"] in seen_urls:
                    fail(f"duplicate package url in versions: {v['url']!r}")
                seen_urls.add(v["url"])
                if "ihu" in v and (
                    not isinstance(v["ihu"], list) or not v["ihu"] or any(x not in IHU_VALID for x in v["ihu"])
                ):
                    fail(f"invalid ihu list in older version {v['version']!r}: {v['ihu']!r}")
                v_path = os.path.join(out_dir, v["url"])
                if not os.path.isfile(v_path):
                    fail(f"older package file missing: {v_path}")
                v_raw = open(v_path, "rb").read()
                if len(v_raw) != v["size"] or len(v_raw) > PKG_MAX:
                    fail(f"older package size mismatch for {v['url']}")
                v_sha = hashlib.sha256(v_raw).hexdigest()
                if v_sha != v["sha256"]:
                    fail(f"older package sha256 mismatch for {v['url']}")
                validate_zip_bytes(v_raw, pid, vcode)
                prev_code = vcode


def write_index_html(out_dir, repo_name, entry, meta):
    esc = html.escape
    ihu_text = ", ".join(entry.get("ihu", IHU_VALID))
    icon_rel = entry.get("icon", "")
    favicon_tag = f'\n  <link rel="icon" type="image/png" href="{esc(icon_rel)}">' if icon_rel else ""
    if icon_rel:
        header_html = (
            f'<div class="app-head">'
            f'<img class="app-icon" src="{esc(icon_rel)}" alt="{esc(entry["name"])}" width="64" height="64">'
            f'<div><strong>{esc(entry["name"])}</strong><div class="ver">v{esc(entry["version"])}</div></div>'
            f'</div>'
        )
    else:
        header_html = f'<strong>{esc(entry["name"])}</strong> &mdash; v{esc(entry["version"])}'
    upstream_sha = meta.get("upstream_sha", "")
    upstream_row = ""
    if upstream_sha:
        short_sha = upstream_sha[:7]
        upstream_row = (
            f"\n      <dt>Upstream Commit</dt>"
            f"<dd><code>{esc(meta.get('upstream_repo', ''))}@{esc(short_sha)}</code></dd>"
        )
    older_block = ""
    if entry.get("versions"):
        items = "\n".join(
            f'      <li><a href="{esc(v["url"])}">v{esc(v["version"])}</a> '
            f'(code <code>{v["versionCode"]}</code>, <code>{v["size"]} bytes</code>)</li>'
            for v in entry["versions"]
        )
        older_block = f"\n    <h3>Previous Versions</h3>\n    <ul>\n{items}\n    </ul>"
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(repo_name)}</title>{favicon_tag}
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 680px; margin: 48px auto; padding: 0 20px; background: #131315; color: #f2f2f5; line-height: 1.6; }}
    .card {{ background: #1f2026; border: 1px solid #30323c; border-radius: 12px; padding: 20px 24px; margin-top: 20px; }}
    .app-head {{ display: flex; align-items: center; gap: 16px; margin-bottom: 12px; }}
    .app-icon {{ border-radius: 14px; flex-shrink: 0; display: block; }}
    .app-head strong {{ font-size: 1.2em; display: block; }}
    .ver {{ color: #a9a9b6; font-size: 0.92em; }}
    code {{ background: #2a2c35; padding: 2px 6px; border-radius: 4px; font-size: 0.92em; word-break: break-all; }}
    a {{ color: #8c7cf6; }}
    dt {{ color: #a9a9b6; font-size: 0.85em; margin-top: 10px; }}
    dd {{ margin: 2px 0 0; }}
    h3 {{ margin: 18px 0 8px; font-size: 1em; color: #d6d6e0; }}
    ul {{ margin: 0; padding-left: 20px; }}
  </style>
</head>
<body>
  <h1>{esc(repo_name)}</h1>
  <p>SPAppstore (Volvo Sensus Homebrew) repository.</p>
  <div class="card">
    {header_html}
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
    </p>{older_block}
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
    ap.add_argument("--icon", default="")
    ap.add_argument("--old-packages-dir", default="")
    ap.add_argument("--max-old", type=int, default=MAX_OLD)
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

    if args.max_old < 0 or args.max_old > MAX_OLD:
        fail(f"--max-old must be between 0 and {MAX_OLD} (got {args.max_old})")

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
    try:
        mf = read_manifest_fields(decode_manifest(open(manifest_path, "rb").read()))
    except ValueError as exc:
        fail(str(exc))
    conf_ver = int(conf["Version"])
    if mf["ApplicationVersion"] != conf_ver:
        fail(f"app.conf Version ({conf_ver}) != ManifestFile.ini ApplicationVersion ({mf['ApplicationVersion']})")

    for key in ("ViewProcessName", "IconPath", "IconPathOTA"):
        ref = mf[key]
        if not ref or not os.path.isfile(os.path.join(args.pkg, ref)):
            fail(f"package directory is missing {key} file: {ref!r}")

    pid = mf["PackageID"]
    pid_hex = f"0x{pid:08X}"
    version_name = conf["VersionName"]
    if not re.fullmatch(r"[A-Za-z0-9._+-]+", version_name):
        fail(f"VersionName contains unsafe filename characters: {version_name!r}")

    try:
        zip_bytes = build_zip_bytes(args.pkg)
    except ValueError as exc:
        fail(str(exc))
    sha256 = hashlib.sha256(zip_bytes).hexdigest()
    pkg_rel = f"packages/{pid_hex}-{version_name}.zip"
    icon_bytes = find_icon_bytes(args.icon, args.app, args.pkg)
    icon_rel = f"images/{pid_hex}.png" if icon_bytes else ""

    old_items = collect_old_versions(
        args.old_packages_dir,
        pid=pid,
        pid_hex=pid_hex,
        current_code=mf["ApplicationVersion"],
        current_url=pkg_rel,
        ihu_list=ihu_list,
        max_old=args.max_old,
    )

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
    if icon_rel:
        entry["icon"] = icon_rel
    if old_items:
        entry["versions"] = [item["entry"] for item in old_items]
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
        "older_versions": [item["entry"]["version"] for item in old_items],
    }

    if os.path.exists(args.out):
        shutil.rmtree(args.out)
    os.makedirs(os.path.join(args.out, "packages"), exist_ok=True)

    with open(os.path.join(args.out, pkg_rel), "wb") as fh:
        fh.write(zip_bytes)

    if icon_bytes:
        os.makedirs(os.path.join(args.out, "images"), exist_ok=True)
        with open(os.path.join(args.out, icon_rel), "wb") as fh:
            fh.write(icon_bytes)

    for item in old_items:
        with open(os.path.join(args.out, item["entry"]["url"]), "wb") as fh:
            fh.write(item["bytes"])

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
    try:
        verify_site(args.out)
    except ValueError as exc:
        fail(str(exc))

    older_note = (
        f", {len(old_items)} older: {', '.join(item['entry']['version'] for item in old_items)}"
        if old_items
        else ""
    )
    print(
        f"packed {pkg_rel} ({len(zip_bytes)} bytes, sha256={sha256[:12]}...) "
        f"version={version_name} (code {mf['ApplicationVersion']}){older_note} -> {args.out}/"
    )


if __name__ == "__main__":
    main()
