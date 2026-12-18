"""Print history: the sliced 3MF files ha-bambulab keeps in its file cache.

ha-bambulab downloads every print it sees into
  <config>/www/media/ha-bambulab/<SERIAL>/prints/<path on printer with "<size>-" prefix>
together with a thumbnail (<name>.png) and the slicer info (<name>.slice_info.config).
These functions only read files and run in the executor.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

_SIZE_PREFIX = re.compile(r"^(\d+)-")
_cache: dict[tuple[str, float], dict[str, Any] | None] = {}


def cache_dirs(config_path: str, media_dirs: dict[str, str], serial: str) -> list[Path]:
    """Possible cache folders of ha-bambulab for one printer (same order ha-bambulab uses)."""
    out = [Path(config_path) / "www" / "media" / "ha-bambulab" / serial]
    local = media_dirs.get("local")
    if local:
        out.append(Path(local) / "ha-bambulab" / serial)
    return out


def display_name(filename: str) -> str:
    name = _SIZE_PREFIX.sub("", filename)
    for ext in (".gcode.3mf", ".3mf"):
        if name.lower().endswith(ext):
            return name[: -len(ext)]
    return name


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def parse_slice_info(text: str | bytes) -> dict[str, Any] | None:
    """Plate number, time, weight and filaments from Metadata/slice_info.config."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    plate = root.find("plate")
    if plate is None:
        return None
    meta = {m.get("key"): m.get("value") for m in plate.findall("metadata")}
    filaments = []
    for f in plate.findall("filament"):
        try:
            fid = int(f.get("id") or 0)
        except ValueError:
            continue
        if fid <= 0:
            continue
        filaments.append({
            "id": fid,
            "type": f.get("type") or "",
            "color": (f.get("color") or "#808080").lstrip("#").upper(),
            "filament_id": f.get("tray_info_idx") or "",
            "grams": round(_num(f.get("used_g")), 2),
        })
    try:
        index = int(meta.get("index") or 1)
    except ValueError:
        index = 1
    return {
        "plate": index,
        "seconds": int(_num(meta.get("prediction"))),
        "grams": round(_num(meta.get("weight")) or sum(x["grams"] for x in filaments), 2),
        "filaments": sorted(filaments, key=lambda x: x["id"]),
    }


def read_info(path: Path) -> dict[str, Any] | None:
    """Slicer info of one cached 3MF (sidecar file first, else from inside the 3MF)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    key = (str(path), mtime)
    if key in _cache:
        return _cache[key]
    info = None
    side = path.with_name(path.name[:-4] + ".slice_info.config")
    try:
        if side.is_file():
            info = parse_slice_info(side.read_bytes())
        if info is None:
            with zipfile.ZipFile(path) as z:
                info = parse_slice_info(z.read("Metadata/slice_info.config"))
    except (OSError, KeyError, zipfile.BadZipFile):
        info = None
    _cache[key] = info
    return info


def list_prints(dirs: list[Path], limit: int = 30) -> list[dict[str, Any]]:
    """Newest cached prints first."""
    found: dict[str, Path] = {}
    for d in dirs:
        prints = d / "prints"
        if not prints.is_dir():
            continue
        for f in prints.rglob("*.3mf"):
            if f.is_file():
                found.setdefault(f.relative_to(d).as_posix(), f)
    files = sorted(found.items(), key=lambda kv: kv[1].stat().st_mtime, reverse=True)[:limit]
    out = []
    for rel, f in files:
        st = f.stat()
        has_thumb = f.with_name(f.name[:-4] + ".png").is_file()
        out.append({
            "file": rel,  # relative to the printer cache folder, e.g. prints/cache/123-Name.gcode.3mf
            "name": display_name(f.name),
            "size": st.st_size,
            "modified": st.st_mtime,
            "thumb": rel[:-4] + ".png" if has_thumb else None,
            "info": read_info(f),
        })
    return out


def resolve(dirs: list[Path], rel: str) -> Path | None:
    """Absolute path of a cached print; None if it does not exist or leaves the cache folder."""
    for d in dirs:
        try:
            p = (d / rel).resolve()
            p.relative_to(d.resolve())
        except (ValueError, OSError):
            continue
        if p.is_file() and p.suffix.lower() == ".3mf" and "prints" in p.relative_to(d.resolve()).parts[:1]:
            return p
    return None


def remote_paths(rel: str, size: int) -> list[str]:
    """Where the file can be on the printer: name as sent by the slicer first, then with size prefix."""
    remote = "/" + rel.split("/", 1)[1] if rel.startswith("prints/") else "/" + rel
    p = Path(remote)
    paths = []
    if p.name.startswith(f"{size}-"):
        paths.append((p.parent / p.name.removeprefix(f"{size}-")).as_posix())
    paths.append(remote)
    return paths
