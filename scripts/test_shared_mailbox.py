"""Shared-mailbox routing. Run: python -m scripts.test_shared_mailbox

Regression for 2026-11-12: dmarc@dmarc-geeks.ch (the managed-DMARC rua for
every customer) was attached to one tenant, so 97 reports for other tenants'
domains were dropped. A mailbox without tenant must route by policy_domain.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.ingest import _pick_owner

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def dom(id_, tenant, verified_days=None):
    v = None if verified_days is None else T0 + timedelta(days=verified_days)
    return SimpleNamespace(id=id_, tenant_id=tenant, verified_at=v)


def check(name, got, want):
    ok = (got.id if got else None) == want
    print(("OK  " if ok else "FAIL"), name, "->", got.id if got else None)
    return ok


results = [
    check("not registered", _pick_owner([]), None),
    check("single unverified owner", _pick_owner([dom(1, 1)]), 1),
    check("single verified owner", _pick_owner([dom(1, 1, 0)]), 1),
    check("verified beats unverified", _pick_owner([dom(5, 2), dom(1, 1, 3)]), 1),
    check("earliest verification wins", _pick_owner([dom(5, 2, 10), dom(1, 1, 3)]), 1),
    check("tie on time -> lower id", _pick_owner([dom(5, 2, 3), dom(1, 1, 3)]), 1),
    check("all unverified = ambiguous", _pick_owner([dom(5, 2), dom(1, 1)]), None),
]
raise SystemExit(0 if all(results) else 1)
