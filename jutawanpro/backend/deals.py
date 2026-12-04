"""
Jutawanpro - Deals pipeline (Phase 3), cloud-backed via the agent's login.

A deal tracks one opportunity from lead -> viewing -> offer -> won/lost, with the
commission earned. It links loosely to a listing (by its Mudah external_id + a
denormalized title) and carries the interested party's name/contact, so it does
not depend on cloud UUID cross-references.
"""
from . import cloud_user as cu
import urllib.parse


def _q(v):
    """URL-encode a value used in a REST filter (never trust ids from the UI)."""
    return urllib.parse.quote(str(v), safe="")

STAGES = ["lead", "viewing", "offer", "won", "lost"]

# Fields the UI may write to a deal row.
_FIELDS = {
    "stage", "viewing_at", "offer_amount", "commission_amount", "closed_at",
    "notes", "assigned_to", "property_ext", "property_title",
    "lead_name", "lead_contact",
}
_INTS = {"offer_amount", "commission_amount"}


def _clean(f):
    out = {}
    for k, v in (f or {}).items():
        if k not in _FIELDS:
            continue
        if k in _INTS:
            try:
                v = int(v) if str(v).strip() != "" else None
            except (TypeError, ValueError):
                v = None
        out[k] = v
    return out


def list_deals():
    r = cu.get("deals?select=*&order=created_at.desc&limit=1000")
    if not r.get("ok"):
        return r
    return {"ok": True, "deals": r.get("data") or []}


def save_deal(fields):
    f = dict(fields or {})
    did = f.pop("id", None)
    payload = _clean(f)
    stage = payload.get("stage")
    # Auto-stamp closed_at when a deal is won/lost; clear it otherwise.
    if stage in ("won", "lost"):
        payload.setdefault("closed_at", __import__("datetime").datetime.utcnow().isoformat() + "+00:00")
    elif stage in ("lead", "viewing", "offer"):
        payload["closed_at"] = None

    if did:
        r = cu.patch("deals", "id=eq." + _q(did), payload)
    else:
        payload.setdefault("stage", "lead")
        payload.setdefault("created_by", cu.me_id())
        if not payload.get("assigned_to"):
            payload["assigned_to"] = cu.me_id()
        r = cu.insert("deals", payload)
    if not r.get("ok"):
        return r
    data = r.get("data")
    row = data[0] if isinstance(data, list) and data else data
    return {"ok": True, "deal": row}


def delete_deal(did):
    r = cu.delete("deals", "id=eq." + _q(did))
    return r if not r.get("ok") else {"ok": True}


def deal_stats():
    """Totals for the dashboard: open pipeline count + won commission this view."""
    r = list_deals()
    if not r.get("ok"):
        return {"ok": False, "open": 0, "won": 0, "commission": 0}
    deals = r["deals"]
    won = [d for d in deals if d.get("stage") == "won"]
    return {
        "ok": True,
        "open": sum(1 for d in deals if d.get("stage") in ("lead", "viewing", "offer")),
        "won": len(won),
        "commission": sum(int(d.get("commission_amount") or 0) for d in won),
    }
