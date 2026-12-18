"""Keep the printer's USB stick small: delete old videos and print files that Home Assistant already has.

Runs blocking FTP calls – only call from the executor. The FTP connection comes from ha-bambulab.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

VIDEO_DIRS = ("/ipcam", "/timelapse")
VIDEO_EXT = (".mp4", ".avi", ".mov")
PRINT_DIRS = ("/", "/cache")
PRINT_EXT = (".3mf", ".gcode")
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _parse_time(month: str, day: str, year_or_time: str, now: datetime) -> datetime | None:
    try:
        mon = _MONTHS[month.lower()[:3]]
        if ":" in year_or_time:
            h, m = (int(x) for x in year_or_time.split(":"))
            dt = datetime(now.year, mon, int(day), h, m)
            if dt > now + timedelta(days=2):  # "Dec 30" seen in January = last year
                dt = dt.replace(year=now.year - 1)
            return dt
        return datetime(int(year_or_time), mon, int(day))
    except (KeyError, ValueError):
        return None


def list_dir(ftp: Any, path: str, now: datetime) -> list[dict[str, Any]]:
    """Files of one folder (unix LIST format as sent by Bambu printers)."""
    lines: list[str] = []
    try:
        ftp.retrlines(f"LIST {path}", lines.append)
    except Exception:  # noqa: BLE001 – folder missing
        return []
    out = []
    for line in lines:
        parts = line.split(None, 8)
        if len(parts) < 9 or parts[8] in (".", ".."):
            continue
        out.append({
            "path": path.rstrip("/") + "/" + parts[8],
            "name": parts[8],
            "dir": line.startswith("d"),
            "size": int(parts[4]) if parts[4].isdigit() else 0,
            "time": _parse_time(parts[5], parts[6], parts[7], now),
        })
    return out


def plan(listing: dict[str, list[dict[str, Any]]], cached: set[tuple[str, int]], days: int, keep: int,
         protect: set[str], now: datetime) -> list[dict[str, Any]]:
    """Files to delete. Pure function, see tests.

    - videos (camera recordings, timelapses) older than `days` plus their thumbnails
    - print files older than `days`, only if Home Assistant has the same file (name + size),
      always keeping the `keep` newest ones and anything in `protect` (current print)
    """
    limit = now - timedelta(days=days)
    old = lambda f: f["time"] is not None and f["time"] < limit  # noqa: E731
    out: list[dict[str, Any]] = []
    for d in VIDEO_DIRS:
        files = [f for f in listing.get(d, []) if not f["dir"]]
        thumbs = listing.get(f"{d}/thumbnail", [])
        for f in files:
            if f["name"].lower().endswith(VIDEO_EXT) and old(f):
                out.append({**f, "kind": "video"})
                stem = f["name"].rsplit(".", 1)[0]
                out.extend({**t, "kind": "thumbnail"} for t in thumbs
                           if not t["dir"] and t["name"].rsplit(".", 1)[0] == stem)
    prints = [f for d in PRINT_DIRS for f in listing.get(d, [])
              if not f["dir"] and f["name"].lower().endswith(PRINT_EXT)]
    prints.sort(key=lambda f: f["time"] or now, reverse=True)
    for f in prints[keep:]:
        if f["name"] in protect or not old(f):
            continue
        if (f["name"], f["size"]) in cached:
            out.append({**f, "kind": "print"})
    return out


def cleanup(connect: Callable[[], Any], cached: set[tuple[str, int]], days: int, keep: int,
            protect: set[str], dry_run: bool) -> dict[str, Any]:
    ftp = connect()
    try:
        now = datetime.now()
        listing = {d: list_dir(ftp, d, now) for d in (*PRINT_DIRS, *VIDEO_DIRS, *(f"{v}/thumbnail" for v in VIDEO_DIRS))}
        todo = plan(listing, cached, days, keep, protect, now)
        deleted = []
        for f in todo:
            if not dry_run:
                try:
                    ftp.delete(f["path"])
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Could not delete %s from the USB stick: %s", f["path"], err)
                    continue
            deleted.append({"path": f["path"], "kind": f["kind"], "size": f["size"]})
        used = sum(f["size"] for fs in listing.values() for f in fs if not f["dir"])
        return {
            "dry_run": dry_run,
            "deleted": deleted,
            "freed_mb": round(sum(f["size"] for f in deleted) / 1e6, 1),
            "files_mb": round(used / 1e6, 1),
        }
    finally:
        try:
            ftp.quit()
        except Exception:  # noqa: BLE001
            pass
