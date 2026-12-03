"""tools/manifest_align.diff: what gets pushed / dropped / only reported."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tools'))
import manifest_align as ma

T = '2026-11-23T09:45:51.920530+00:00'
E = dict(checksum='md5:a', size=10, depo_id=1, bucket_url='b', filename='f', uploaded_at=T)
loc = {
    'same': dict(E),
    'bookkeeping': dict(E, meta_rev=2, prev_uploaded_at='x'),   # host-local stamps: not aligned
    'checksum': dict(E, checksum='md5:fixed'),                  # same stamp, corrected checksum
    'status': dict(E, status='cf'),
    'missing': dict(E),
}
peer = {
    'same': dict(E, download_url='u'),
    'bookkeeping': dict(E, stripped_at='y'),
    'checksum': dict(E),
    'status': dict(E, status=None),
    'tombstoned': dict(E, uploaded_at='2026-05-04T08:57:46.192462+00:00'),
    'reuploaded': dict(E, uploaded_at='2026-07-01T00:00:00.000000+00:00'),
    'peer_only': dict(E),
}
tombs = {'tombstoned': '2026-06-06T06:12:03.778664', 'reuploaded': '2026-06-06T06:12:03.778664'}
push, drop, unknown = ma.diff(loc, peer, tombs)
assert sorted(push) == ['checksum', 'missing', 'status'], push
assert drop == ['tombstoned'], drop
assert sorted(unknown) == ['peer_only', 'reuploaded'], unknown
print('ok')
