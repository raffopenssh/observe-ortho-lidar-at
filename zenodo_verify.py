"""Verify one Zenodo product file byte-for-byte on THIS host.

Why: a manifest record can disagree with Zenodo's own checksum for the same
file (same size, same upload time, different md5).  Only the bytes decide
whether the *file* or the *record* is wrong, and the primary is metered —
so any idle peer downloads the file, hashes it and checks the GeoPackage,
and reports a small JSON verdict.  The file is deleted afterwards.

    POST /api/v1/admin/zenodo_verify {"key": "<manifest key>", "entry": {…}?}
    GET  /api/v1/admin/zenodo_verify?key=<manifest key>

The job is a detached child process (``python3 zenodo_verify.py --run KEY``)
so a 2 GB download never lives in a gunicorn worker; state is one JSON file
per key in ``data/zenodo_verify/``.  A ``srv`` restart kills the child — the
state then reads ``dead`` and the caller simply POSTs again.

Verdict fields: ``md5`` / ``size`` of the downloaded bytes, ``md5_manifest``,
``md5_zenodo`` (deposition record), ``sqlite_integrity``, ``application_id``,
``gpkg_contents`` and per-table row counts.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIR = HERE / "data" / "zenodo_verify"
MANIFEST = HERE / "data" / "austria_processor" / "zenodo_manifest.json"
FREE_MARGIN = 2 * 1024 ** 3
STALE_S = 180          # no heartbeat for this long + pid gone → dead


def _safe(key: str) -> str:
    import re
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,120}", key or ""):
        raise ValueError("bad key")
    return key


def _state_path(key: str) -> Path:
    return DIR / f"{_safe(key)}.json"


def _write(key: str, st: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    st["updated"] = time.time()
    tmp = _state_path(key).with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    os.replace(tmp, _state_path(key))


def status(key: str) -> dict:
    try:
        st = json.loads(_state_path(key).read_text())
    except FileNotFoundError:
        return {"key": key, "state": "none"}
    except Exception as e:  # noqa: BLE001
        return {"key": key, "state": "unreadable", "error": str(e)}
    if st.get("state") in ("downloading", "checking", "starting"):
        alive = False
        try:
            os.kill(int(st.get("pid") or 0), 0)
            alive = True
        except Exception:  # noqa: BLE001
            pass
        if not alive and time.time() - float(st.get("updated") or 0) > 5:
            st["state"] = "dead"
    return st


def _entry_for(key: str, entry: dict | None) -> dict:
    if not entry:
        entry = (json.loads(MANIFEST.read_text()).get("entries") or {}).get(key)
    if not isinstance(entry, dict):
        raise KeyError(f"{key} not in manifest and no entry given")
    out = {k: entry.get(k) for k in ("bucket_url", "filename", "size", "checksum", "depo_id", "uploaded_at")}
    import zenodo_client as zc
    url = f"{out['bucket_url']}/{out['filename']}"
    if not out["bucket_url"] or not out["filename"] or "/" in str(out["filename"]) \
            or not zc.is_zenodo_url(url):
        raise ValueError("entry has no Zenodo bucket URL")
    return out


def start(key: str, entry: dict | None = None, force: bool = False) -> dict:
    """Launch the detached job (idempotent while one is running or done)."""
    _safe(key)
    cur = status(key)
    if cur.get("state") in ("starting", "downloading", "checking") and not force:
        return cur
    if cur.get("state") == "done" and not force:
        return cur
    ent = _entry_for(key, entry)
    DIR.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(DIR).free
    need = int(ent.get("size") or 0) + FREE_MARGIN
    if free < need:
        st = {"key": key, "state": "refused", "error": f"disk: free {free} < need {need}"}
        _write(key, st)
        return st
    (DIR / f"{key}.entry.json").write_text(json.dumps(ent))
    st = {"key": key, "state": "starting", "entry": ent, "started": time.time(), "pid": 0}
    _write(key, st)
    log = open(DIR / f"{key}.log", "ab")
    p = subprocess.Popen(["nice", "-n", "10", sys.executable, str(HERE / "zenodo_verify.py"), "--run", key],
                         cwd=str(HERE), stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    st["pid"] = p.pid
    _write(key, st)
    return st


def _gpkg_checks(path: Path) -> dict:
    out: dict = {}
    with open(path, "rb") as fh:
        out["sqlite_header"] = fh.read(16) == b"SQLite format 3\x00"
    if not out["sqlite_header"]:
        return out
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        out["application_id"] = hex(c.execute("PRAGMA application_id").fetchone()[0])
        t0 = time.time()
        try:
            rows = [r[0] for r in c.execute("PRAGMA integrity_check(20)").fetchall()]
            out["sqlite_integrity"] = rows[0] if rows == ["ok"] else rows
        except sqlite3.DatabaseError as e:
            out["sqlite_integrity"] = f"error: {e}"
        out["integrity_s"] = round(time.time() - t0, 1)
        try:
            tabs = [r[0] for r in c.execute("SELECT table_name FROM gpkg_contents ORDER BY 1")]
            out["gpkg_contents"] = tabs
            cnt = {}
            for t in tabs:
                try:
                    cnt[t] = c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                except sqlite3.DatabaseError as e:
                    cnt[t] = f"error: {e}"
            out["rows"] = cnt
        except sqlite3.DatabaseError as e:
            out["gpkg_contents"] = f"error: {e}"
    finally:
        c.close()
    return out


def run(key: str, keep: bool = False) -> dict:
    import requests
    import zenodo_client as zc
    ent = json.loads((DIR / f"{key}.entry.json").read_text())
    url = f"{ent['bucket_url']}/{ent['filename']}"
    dest = DIR / f"{key}.part"
    st = {"key": key, "state": "downloading", "entry": ent, "pid": os.getpid(),
          "started": time.time(), "bytes": 0}
    _write(key, st)
    try:
        md5 = hashlib.md5()
        n = 0
        last = time.time()
        for attempt in range(1, 4):       # restart from 0 — the md5 must cover one clean stream
            md5 = hashlib.md5()
            n = 0
            try:
                with requests.get(url, headers=zc.auth_headers(url), stream=True, timeout=(20, 120)) as r:
                    r.raise_for_status()
                    with open(dest, "wb") as fh:
                        for chunk in r.iter_content(4 * 1024 * 1024):
                            fh.write(chunk)
                            md5.update(chunk)
                            n += len(chunk)
                            if time.time() - last > 10:
                                last = time.time()
                                st.update(bytes=n, attempt=attempt)
                                _write(key, st)
                break
            except Exception as e:  # noqa: BLE001
                st.update(last_error=f"{type(e).__name__}: {e}"[:300], attempt=attempt)
                _write(key, st)
                if attempt == 3:
                    raise
                time.sleep(30)
        st.update(bytes=n, size=n, md5=md5.hexdigest(), download_s=round(time.time() - st["started"], 1),
                  md5_manifest=str(ent.get("checksum") or "").split(":")[-1],
                  size_manifest=int(ent.get("size") or 0), state="checking")
        _write(key, st)
        # Zenodo's own record of the file (cheap JSON GET).
        try:
            rr = requests.get(f"https://zenodo.org/api/deposit/depositions/{int(ent['depo_id'])}",
                              headers=zc.auth_headers("https://zenodo.org/"), timeout=(20, 60))
            f = next((x for x in (rr.json().get("files") or []) if x.get("filename") == ent["filename"]), {})
            st["md5_zenodo"] = str(f.get("checksum") or "").split(":")[-1]
            st["size_zenodo"] = f.get("filesize")
        except Exception as e:  # noqa: BLE001
            st["md5_zenodo_error"] = str(e)[:200]
        if str(ent["filename"]).endswith(".gpkg"):
            st["gpkg"] = _gpkg_checks(dest)
        st["matches"] = {"manifest": st["md5"] == st["md5_manifest"],
                         "zenodo": st["md5"] == st.get("md5_zenodo")}
        st["state"] = "done"
        st["finished"] = time.time()
    except Exception as e:  # noqa: BLE001
        st.update(state="failed", error=f"{type(e).__name__}: {e}"[:500])
    finally:
        if not keep:
            try:
                dest.unlink()
            except OSError:
                pass
        _write(key, st)
    return st


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--run":
        print(json.dumps(run(sys.argv[2], keep="--keep" in sys.argv), indent=1))
    elif len(sys.argv) >= 3 and sys.argv[1] == "--status":
        print(json.dumps(status(sys.argv[2]), indent=1))
    else:
        print(__doc__)
