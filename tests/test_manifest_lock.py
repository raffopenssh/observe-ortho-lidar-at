"""Manifest write lock + merge-on-save (zenodo_client).

    python3 tests/test_manifest_lock.py
"""
import json
import multiprocessing as mp
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import zenodo_client as zc  # noqa: E402
from zenodo_client import Entry, Manifest, manifest_write_lock, write_manifest_entries  # noqa: E402


def _e(key, ts="2026-01-01T00:00:00+00:00", size=1):
    return Entry(key=key, depo_id=1, bucket_url="https://zenodo.org/api/files/x", filename=key,
                 size=size, checksum="md5:0", uploaded_at=ts, version="v2")


def _disk(p):
    return json.loads(Path(p).read_text())["entries"]


def _raw_rmw(p, fn):
    with manifest_write_lock(p):
        ents = _disk(p)
        fn(ents)
        write_manifest_entries(p, ents)


def test_stale_instance_does_not_revert(tmp):
    p = tmp / "m.json"
    a = Manifest(p); a.set("k_old", _e("k_old", size=1)); a.set("gone", _e("gone")); a.save()
    stale = Manifest(p)                     # long-lived copy (the processor)
    # another writer: updates k_old, adds k_new, deletes 'gone'
    def other(ents):
        ents["k_old"]["size"] = 99
        ents["k_new"] = _e("k_new").to_dict()
        ents["k_new"]["adopted_at"] = "x"
        del ents["gone"]
    _raw_rmw(p, other)
    stale.set("mine", _e("mine"))
    stale.save()
    d = _disk(p)
    assert d["k_old"]["size"] == 99, "other writer's update reverted"
    assert "k_new" in d and "mine" in d
    assert "gone" not in d, "deleted record resurrected"
    assert stale.get("k_new") is not None and stale.get("gone") is None   # memory = merged


def test_own_set_and_delete_win(tmp):
    p = tmp / "m.json"
    a = Manifest(p); a.set("x", _e("x", size=1)); a.set("y", _e("y")); a.save()
    b = Manifest(p)
    _raw_rmw(p, lambda ents: ents["x"].update(size=5))
    b.set("x", _e("x", size=7)); b.delete("y"); b.save()
    d = _disk(p)
    assert d["x"]["size"] == 7 and "y" not in d
    # nothing dirty any more: a later foreign change to x survives our next save
    _raw_rmw(p, lambda ents: ents["x"].update(size=8))
    b.set("z", _e("z")); b.save()
    assert _disk(p)["x"]["size"] == 8


def test_unchanged_file_is_plain_save(tmp):
    p = tmp / "m.json"
    a = Manifest(p); a.set("x", _e("x")); a.save()
    calls = []
    orig = a._read_disk_entries
    a._read_disk_entries = lambda: (calls.append(1), orig())[1]
    a.set("y", _e("y")); a.save()
    assert not calls, "re-read although nobody else wrote"
    assert set(_disk(p)) == {"x", "y"}


def test_corrupt_disk_falls_back_to_memory(tmp):
    p = tmp / "m.json"
    a = Manifest(p); a.set("x", _e("x")); a.save()
    p.write_text("{ not json")
    a.set("y", _e("y")); a.save()
    assert set(_disk(p)) == {"x", "y"}


def test_failed_write_keeps_dirty(tmp):
    p = tmp / "m.json"
    a = Manifest(p); a.set("x", _e("x")); a.save()
    b = Manifest(p)
    b.set("mine", _e("mine"))
    orig = zc.write_manifest_entries
    zc.write_manifest_entries = lambda *a_, **k: (_ for _ in ()).throw(OSError("disk full"))
    try:
        try:
            b.save(); raise AssertionError("no raise")
        except OSError:
            pass
    finally:
        zc.write_manifest_entries = orig
    _raw_rmw(p, lambda ents: ents.update(other=_e("other").to_dict()))
    b.save()
    assert set(_disk(p)) == {"x", "mine", "other"}


def test_reentrant_and_exclusive(tmp):
    p = tmp / "m.json"
    with manifest_write_lock(p) as g1:
        with manifest_write_lock(p) as g2:
            assert g1 and g2
        got = []
        t = threading.Thread(target=lambda: got.append(
            manifest_write_lock(p, timeout=0.3).__enter__()))
        t.start(); t.join()
        assert got == [False], "second thread got the lock while held"
    with manifest_write_lock(p, timeout=0.3) as g:
        assert g, "lock not released"


def test_kill_switch(tmp):
    p = tmp / "m.json"
    a = Manifest(p); a.set("x", _e("x")); a.save()
    b = Manifest(p)
    _raw_rmw(p, lambda ents: ents.update(other=_e("other").to_dict()))
    (tmp / "manifest_lock_off").write_text("")
    try:
        with manifest_write_lock(p) as g:
            assert g is False
        b.set("mine", _e("mine")); b.save()
        assert set(_disk(p)) == {"x", "mine"}, "kill switch must give the legacy whole-file save"
    finally:
        (tmp / "manifest_lock_off").unlink()


def _worker(args):
    p, wid, n = args
    m = Manifest(p)                         # one long-lived instance per process
    for i in range(n):
        k = f"w{wid}_{i}"
        if i % 2:
            m.set(k, _e(k)); m.save()
        else:
            _raw_rmw(p, lambda ents, k=k: ents.update({k: _e(k).to_dict()}))
    return wid


def test_multiprocess_no_lost_update(tmp):
    p = tmp / "m.json"
    Manifest(p).save()
    W, N = 6, 25
    with mp.Pool(W) as pool:
        pool.map(_worker, [(str(p), w, N) for w in range(W)])
    d = _disk(p)
    missing = [f"w{w}_{i}" for w in range(W) for i in range(N) if f"w{w}_{i}" not in d]
    assert not missing, f"{len(missing)} lost updates, e.g. {missing[:5]}"
    assert not list(tmp.glob(".manifest_*.tmp"))


def test_holder_death_releases(tmp):
    p = tmp / "m.json"
    pid = os.fork()
    if pid == 0:
        manifest_write_lock(p).__enter__()
        os._exit(0)                         # dies holding the flock
    os.waitpid(pid, 0)
    t0 = time.time()
    with manifest_write_lock(p, timeout=5) as g:
        assert g and time.time() - t0 < 1


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            with tempfile.TemporaryDirectory() as d:
                try:
                    fn(Path(d)); print("ok  ", name)
                except Exception as e:  # noqa: BLE001
                    fails += 1; print("FAIL", name, repr(e))
    sys.exit(1 if fails else 0)
