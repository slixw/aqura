#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
"""Build a runnable Aqura release from an official Zen Browser Linux tarball.

This does not compile Gecko. It takes the official Zen 1.27b (Gecko 162)
Linux x86_64 build, rebrands it as Aqura, injects Aqura's performance
defaults, applies the Aqura UI performance tweaks to browser/omni.ja, and
re-packs a tarball plus (optionally) an AppImage.

Usage:
    python3 scripts/build-aqura-from-release.py \
        --source /path/to/zen.linux-x86_64.tar.xz \
        --out-dir dist --appimage

The source can be either the extracted release directory or the .tar.xz.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
EOCD = b"PK\x05\x06"
CDH = b"PK\x01\x02"
LFH = b"PK\x03\x04"


# ---------------------------------------------------------------------------
# Minimal omni.ja reader / writer
# ---------------------------------------------------------------------------

def extract_omni(archive: Path, dest: Path) -> int:
    data = archive.read_bytes()
    pos = data.rfind(EOCD)
    if pos < 0:
        raise ValueError(f"{archive}: no end-of-central-directory record")
    (_disk, _cd_disk, _n_disk, n_total, _cd_size, cd_off, _clen) = (
        struct.unpack_from("<HHHHIIH", data, pos + 4)
    )
    off = cd_off
    count = 0
    for _ in range(n_total):
        if data[off:off + 4] != CDH:
            raise ValueError(f"{archive}: bad central directory entry at {off}")
        (
            ver_made, _ver_need, _flags, method, mtime, mdate, _crc,
            csize, _usize, fnlen, extralen, comlen, _disk_start,
            _iattr, eattr, lho,
        ) = struct.unpack_from("<HHHHHHIIIHHHHHII", data, off + 4)
        fn = data[off + 46:off + 46 + fnlen].decode("utf-8", "replace")
        off += 46 + fnlen + extralen + comlen
        if data[lho:lho + 4] != LFH:
            raise ValueError(f"{archive}: bad local header for {fn} at {lho}")
        (lver, lflags, lmethod, lmtime, lmdate, lcrc, lcsize, lusize,
         lfnlen, lextralen) = struct.unpack_from("<HHHHHIIIHH", data, lho + 4)
        start = lho + 30 + lfnlen + lextralen
        raw = data[start:start + lcsize]
        if lmethod == 0:
            content = raw
        elif lmethod == 8:
            import zlib
            content = zlib.decompress(raw, -15)
        else:
            raise ValueError(f"{archive}: unsupported method {lmethod} for {fn}")
        out = dest / fn
        if fn.endswith("/"):
            out.mkdir(parents=True, exist_ok=True)
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(content)
        mode = 0o755 if (eattr >> 16) & 0o111 else 0o644
        os.chmod(out, mode)
        count += 1
    return count


def pack_omni(src_dir: Path, archive: Path) -> None:
    """Write a stored (uncompressed) zip, mirroring Mozilla's omni.ja.

    Gecko memory-maps omni.ja entries at startup, so stored entries avoid
    decompression work on the startup path. Outer packaging (tar.xz /
    squashfs) still compresses the file as a whole. nsZipArchive reads
    standard zip layouts, so this loads like the original archive.
    """
    tmp = archive.with_suffix(archive.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
        for root, dirs, files in os.walk(src_dir):
            dirs.sort()
            files.sort()
            for fn in files:
                p = Path(root) / fn
                arc = p.relative_to(src_dir).as_posix()
                zi = zipfile.ZipInfo(arc)
                zi.compress_type = zipfile.ZIP_STORED
                zi.external_attr = (
                    (0o755 if os.access(p, os.X_OK) else 0o644) << 16
                )
                zf.writestr(zi, p.read_bytes())
    os.replace(tmp, archive)


# ---------------------------------------------------------------------------
# Prefs (tiny YAML subset used by prefs/**/*.yaml)
# ---------------------------------------------------------------------------

def parse_pref_yaml(path: Path) -> list[tuple[str, str]]:
    """Return [(name, js_literal)] for a prefs YAML file."""
    prefs: list[tuple[str, str]] = []
    cur_name: str | None = None
    cur_value: str | None = None
    in_condition = False

    def flush() -> None:
        nonlocal cur_name, cur_value
        if cur_name is not None and cur_value is not None:
            prefs.append((cur_name, cur_value))
        cur_name = None
        cur_value = None

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- name:"):
            flush()
            cur_name = line.split(":", 1)[1].strip().strip("\"'")
            in_condition = False
            continue
        if cur_name is None:
            continue
        if line.startswith("value:"):
            raw = line.split(":", 1)[1].strip()
            if raw.startswith(('"', "'")):
                if raw.startswith("'"):
                    cur_value = json.dumps(raw[1:-1])
                else:
                    cur_value = raw
            elif raw in ("true", "false"):
                cur_value = raw
            elif re.fullmatch(r"-?\d+", raw):
                cur_value = raw
            elif re.fullmatch(r"-?\d+\.\d+", raw):
                cur_value = raw
            else:
                cur_value = json.dumps(raw)
        elif line.startswith("condition:"):
            in_condition = True
        elif line.startswith(("type:", "mirror:", "locked:", "sticky:", "hidden:", "cpptype:")):
            continue
        # Conditions are intentionally not evaluated here; the repackaged
        # prefs/aqura files do not use them. Ignore conditional entries.
        elif in_condition:
            continue
    flush()
    return prefs


def load_aqura_prefs(prefs_dir: Path, extra_files: list[Path]) -> list[tuple[str, str]]:
    files = sorted(prefs_dir.glob("*.yaml")) + sorted(prefs_dir.glob("*.yml"))
    files += extra_files
    seen: dict[str, str] = {}
    for path in files:
        if not path.exists():
            continue
        for name, value in parse_pref_yaml(path):
            seen[name] = value
    return sorted(seen.items())


def write_autoconfig(work: Path, prefs: list[tuple[str, str]]) -> None:
    pref_dir = work / "defaults" / "pref"
    pref_dir.mkdir(parents=True, exist_ok=True)
    (pref_dir / "aqura.js").write_text(
        "// Aqura autoconfig bootstrap.\n"
        'pref("general.config.filename", "aqura.cfg");\n'
        'pref("general.config.obscure_value", 0);\n',
        encoding="utf-8",
    )
    lines = ["// Aqura autoconfig (the first line is ignored by Gecko)."]
    for name, value in prefs:
        lines.append(f"defaultPref({json.dumps(name)}, {value});")
    (work / "aqura.cfg").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Branding / omni patching
# ---------------------------------------------------------------------------

BRAND_REPLACEMENTS = {
    "-brand-shorter-name": "Aqura",
    "-brand-short-name": "Aqura",
    "-brand-full-name": "Aqura Browser",
    "-brand-product-name": "Aqura Browser",
    "-vendor-short-name": "Aqura Contributors",
}

URL_REPLACEMENTS = {
    "https://zen-browser.app/whatsnew?v=%VERSION%":
        "https://github.com/aqura-browser/aqura/releases",
    "https://zen-browser.app/welcome/": "",
    "https://zen-browser.app/privacy-policy/": "",
    "https://zen-browser.app/download/":
        "https://github.com/aqura-browser/aqura/releases",
    "https://zen-browser.app/release-notes/latest/":
        "https://github.com/aqura-browser/aqura/releases",
    "https://zen-browser.app/whatsnew/":
        "https://github.com/aqura-browser/aqura/releases",
    "https://www.zen-browser.app/release-notes/%VERSION%/":
        "https://github.com/aqura-browser/aqura/releases",
    "https://zen-browser.app/release-notes/%VERSION%/":
        "https://github.com/aqura-browser/aqura/releases",
}


def patch_brand_ftl(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    out = []
    for line in text.splitlines():
        m = re.match(r"^(\s*)(-[a-z-]+)\s*=\s*(.*)$", line)
        if m and m.group(2) in BRAND_REPLACEMENTS:
            out.append(f"{m.group(1)}{m.group(2)} = {BRAND_REPLACEMENTS[m.group(2)]}")
        else:
            out.append(line)
    path.write_text("\n".join(out) + ("\n" if text.endswith("\n") else ""), encoding="utf-8")


def patch_localization_ftl(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if "Zen" not in text:
        return
    text = text.replace("Zen Browser", "Aqura Browser")
    text = re.sub(r"\bZen\b", "Aqura", text)
    path.write_text(text, encoding="utf-8")


def patch_omni(omni_dir: Path, branding: Path) -> None:
    # Brand names in every locale.
    for ftl in omni_dir.glob("localization/*/branding/brand.ftl"):
        patch_brand_ftl(ftl)
    for ftl in omni_dir.glob("localization/**/*.ftl"):
        patch_localization_ftl(ftl)

    # Point default welcome/update links away from upstream Zen.
    branding_prefs = omni_dir / "defaults" / "preferences" / "firefox-branding.js"
    if branding_prefs.exists():
        text = branding_prefs.read_text(encoding="utf-8")
        for old, new in URL_REPLACEMENTS.items():
            text = text.replace(old, new)
        branding_prefs.write_text(text, encoding="utf-8")

    # Branding assets shipped inside browser/omni.ja.
    content = branding / "content"
    target = omni_dir / "chrome" / "browser" / "content" / "branding"
    if target.exists():
        for name in (
            "about-logo.png",
            "about-logo@2x.png",
            "about-logo.svg",
            "about-logo-private.png",
            "about-logo-private@2x.png",
            "about-logo-private.svg",
            "about-wordmark.svg",
            "firefox-wordmark.svg",
        ):
            src = content / name
            if src.exists():
                shutil.copy2(src, target / name)
        for size in (16, 32, 48, 64, 128):
            src = branding / f"logo{size}.png"
            if src.exists():
                shutil.copy2(src, target / f"icon{size}.png")
        if (branding / "logo256.png").exists():
            shutil.copy2(branding / "logo256.png", target / "about.png")
        if (branding / "document.ico").exists():
            shutil.copy2(branding / "document.ico", target / "document.ico")

    # Aqura UI performance tweaks (mirrors src/zen changes).
    css_patches = {
        "chrome/browser/content/browser/zen-styles/zen-compact-mode.css": (
            "backdrop-filter: blur(42px) !important;",
            "backdrop-filter: blur(24px) !important;",
        ),
        "chrome/browser/content/browser/zen-styles/zen-omnibox.css": (
            "backdrop-filter: blur(40px) !important;",
            "backdrop-filter: blur(24px) !important;",
        ),
    }
    for rel, (old, new) in css_patches.items():
        p = omni_dir / rel
        if p.exists():
            text = p.read_text(encoding="utf-8")
            if old in text:
                p.write_text(text.replace(old, new), encoding="utf-8")

    # Aqura defaults are appended to firefox.js by the caller as well, so they
    # apply even in builds that ignore autoconfig.

    # JS performance throttles (mirrors src/zen changes; no-op when the
    # exact upstream snippets are absent, e.g. in older releases).
    space_manager = omni_dir / "modules" / "zen" / "ZenSpaceManager.mjs"
    if space_manager.exists():
        text = space_manager.read_text(encoding="utf-8")
        if "Aqura: coalesce window-resize" not in text:
            text = text.replace(
                "  #queuedContainersUpdate = 0;\n",
                "  #queuedContainersUpdate = 0;\n\n"
                "  // Aqura: coalesce window-resize bursts (e.g. dragging a window edge) into\n"
                "  // one relayout per frame instead of one per resize event.\n"
                "  #queuedResize = 0;\n",
                1,
            )
            text = text.replace(
                "        this._pinnedTabsResizeObserver = null;\n",
                "        this._pinnedTabsResizeObserver = null;\n"
                "        if (this.#queuedResize) {\n"
                "          window.cancelAnimationFrame(this.#queuedResize);\n"
                "          this.#queuedResize = 0;\n"
                "        }\n",
                1,
            )
            text = text.replace(
                "      document.documentElement.hasAttribute(\"inDOMFullscreen\")\n"
                "    ) {\n"
                "      return;\n"
                "    }\n"
                "    gZenUIManager.updateTabsToolbar(!!event);",
                "      document.documentElement.hasAttribute(\"inDOMFullscreen\")\n"
                "    ) {\n"
                "      return;\n"
                "    }\n"
                "    // Aqura: coalesce resize-event bursts into one pass per animation frame.\n"
                "    // Direct calls (startup/restore) still run immediately.\n"
                "    if (event && !this.#queuedResize) {\n"
                "      const resizeEvent = event;\n"
                "      this.#queuedResize = window.requestAnimationFrame(() => {\n"
                "        this.#queuedResize = 0;\n"
                "        this.onWindowResize(resizeEvent);\n"
                "      });\n"
                "      return;\n"
                "    }\n"
                "    gZenUIManager.updateTabsToolbar(!!event);",
                1,
            )
            space_manager.write_text(text, encoding="utf-8")


def append_prefs_to_firefox_js(omni_dir: Path, prefs: list[tuple[str, str]]) -> None:
    firefox_js = omni_dir / "defaults" / "preferences" / "firefox.js"
    if not firefox_js.exists():
        return
    lines = ["\n// --- Aqura performance / fork defaults ---"]
    for name, value in prefs:
        lines.append(f"pref({json.dumps(name)}, {value});")
    with firefox_js.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Release tree patching
# ---------------------------------------------------------------------------

def patch_ini_file(path: Path, replacements: list[tuple[str, str]]) -> None:
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    for old, new in replacements:
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


def prepare_tree(source: Path, work_root: Path, branding: Path,
                 prefs: list[tuple[str, str]], version: str) -> Path:
    if source.is_file():
        extract_dir = work_root / "source"
        extract_dir.mkdir(parents=True)
        with tarfile.open(source, "r:*") as tf:
            tf.extractall(extract_dir, filter="data")
        roots = [p for p in extract_dir.iterdir() if p.is_dir()]
        src_root = roots[0] if len(roots) == 1 else extract_dir
    else:
        src_root = source

    app = work_root / "aqura"
    shutil.copytree(src_root, app, symlinks=True)

    # Binary name.
    if (app / "zen").exists() and not (app / "aqura").exists():
        (app / "zen").rename(app / "aqura")

    # Application metadata.
    app_ini = [
        ("Vendor=Mozilla", "Vendor=Aqura Contributors"),
        ("Name=Zen", "Name=Aqura"),
        ("RemotingName=zen", "RemotingName=aqura"),
        ("Profile=zen", "Profile=aqura"),
        ("Version=1.27b", f"Version={version}"),
        ("https://github.com/zen-browser/desktop",
         "https://github.com/aqura-browser/aqura"),
        ("https://updates.zen-browser.app/updates/browser/%BUILD_TARGET%/%CHANNEL%/update.xml",
         "https://updates.aqura.invalid/updates/browser/%BUILD_TARGET%/%CHANNEL%/update.xml"),
    ]
    patch_ini_file(app / "application.ini", app_ini)
    patch_ini_file(app / "browser" / "application.ini", app_ini)
    patch_ini_file(app / "platform.ini", [
        ("https://github.com/zen-browser/desktop",
         "https://github.com/aqura-browser/aqura"),
    ])
    patch_ini_file(app / "updater.ini", [
        ("Title=Zen Update", "Title=Aqura Update"),
        ("Info=Zen is installing", "Info=Aqura is installing"),
    ])

    # Icons outside omni.ja.
    icon_dir = app / "browser" / "chrome" / "icons" / "default"
    if icon_dir.exists():
        for size in (16, 32, 48, 64, 128):
            src = branding / f"logo{size}.png"
            if src.exists():
                shutil.copy2(src, icon_dir / f"default{size}.png")
        src = branding / "logo64.png"
        if src.exists() and (icon_dir / "updater.png").exists():
            shutil.copy2(src, icon_dir / "updater.png")
    if (app / "icons" / "updater.png").exists():
        shutil.copy2(branding / "logo64.png", app / "icons" / "updater.png")

    # Patch browser/omni.ja.
    omni_path = app / "browser" / "omni.ja"
    if omni_path.exists():
        omni_dir = work_root / "omni-browser"
        extract_omni(omni_path, omni_dir)
        patch_omni(omni_dir, branding)
        append_prefs_to_firefox_js(omni_dir, prefs)
        pack_omni(omni_dir, omni_path)

    write_autoconfig(app, prefs)
    return app


# ---------------------------------------------------------------------------
# Packaging
# ---------------------------------------------------------------------------

def build_tarball(app: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "aqura.linux-x86_64.tar.xz"
    subprocess.run(
        ["tar", "-cJf", str(out), "-C", str(app.parent), "aqura"],
        check=True,
    )
    return out


def download(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {url}")
    urllib.request.urlretrieve(url, dest)
    return dest


def build_appimage(app: Path, out_dir: Path, branding: Path, version: str,
                   tools_dir: Path) -> Path:
    appdir = app.parent / "AppDir"
    shutil.copytree(REPO_ROOT / "build" / "AppDir", appdir)
    # Move the application tree into the AppDir root.
    for entry in app.iterdir():
        dest = appdir / entry.name
        if dest.exists():
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink()
        shutil.move(str(entry), str(dest))
    icon = branding / "logo128.png"
    (appdir / "usr" / "share" / "icons" / "hicolor" / "128x128" / "apps").mkdir(
        parents=True, exist_ok=True)
    shutil.copy2(icon, appdir / "usr" / "share" / "icons" / "hicolor" / "128x128" / "apps" / "aqura.png")
    shutil.copy2(icon, appdir / "aqura.png")
    if (appdir / ".DirIcon").exists() or (appdir / ".DirIcon").is_symlink():
        (appdir / ".DirIcon").unlink()
    os.symlink("aqura.png", appdir / ".DirIcon")
    desktop = appdir / "aqura.desktop"
    desktop.write_text(
        desktop.read_text(encoding="utf-8").replace("$VERSION", version),
        encoding="utf-8",
    )
    os.chmod(appdir / "AppRun", 0o755)

    appimagetool = download(
        "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage",
        tools_dir / "appimagetool-x86_64.AppImage",
    )
    runtime = download(
        "https://github.com/VHSgunzo/uruntime/releases/latest/download/uruntime-appimage-squashfs-lite-x86_64",
        tools_dir / "uruntime-appimage-squashfs-lite-x86_64",
    )
    for f in (appimagetool, runtime):
        os.chmod(f, 0o755)
    # Keep the uruntime mountpoint so repeated launches are fast.
    data = runtime.read_bytes()
    data = re.sub(rb"URUNTIME_MOUNT=[0-9]", b"URUNTIME_MOUNT=0", data)
    runtime.write_bytes(data)

    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "aqura-x86_64.AppImage"
    if out.exists():
        out.unlink()
    env = os.environ.copy()
    env.setdefault("APPIMAGE_EXTRACT_AND_RUN", "1")
    subprocess.run(
        [
            str(appimagetool),
            str(appdir),
            str(out),
            "--runtime-file",
            str(runtime),
        ],
        check=True,
        env=env,
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", required=True,
                    help="Extracted Zen release dir or zen.linux-x86_64.tar.xz")
    ap.add_argument("--branding", default=str(REPO_ROOT / "configs" / "branding" / "release"))
    ap.add_argument("--prefs-dir", default=str(REPO_ROOT / "prefs" / "aqura"))
    ap.add_argument("--extra-prefs", action="append", default=[
        str(REPO_ROOT / "prefs" / "zen" / "updates.yaml"),
    ])
    ap.add_argument("--out-dir", default=str(REPO_ROOT / "dist"))
    ap.add_argument("--version", default="1.0.0")
    ap.add_argument("--appimage", action="store_true")
    ap.add_argument("--keep-work", action="store_true")
    args = ap.parse_args()

    source = Path(args.source).resolve()
    branding = Path(args.branding).resolve()
    out_dir = Path(args.out_dir).resolve()
    prefs = load_aqura_prefs(Path(args.prefs_dir), [Path(p) for p in args.extra_prefs])
    print(f"Loaded {len(prefs)} Aqura prefs")

    work_root = Path(tempfile.mkdtemp(prefix="aqura-build-", dir="/tmp/opencode"))
    try:
        app = prepare_tree(source, work_root, branding, prefs, args.version)
        tarball = build_tarball(app, out_dir)
        print(f"Built {tarball}")
        if args.appimage:
            ai = build_appimage(app, out_dir, branding, args.version,
                                work_root / "tools")
            print(f"Built {ai}")
        if args.keep_work:
            print(f"Work directory kept at {work_root}")
    finally:
        if not args.keep_work:
            shutil.rmtree(work_root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
