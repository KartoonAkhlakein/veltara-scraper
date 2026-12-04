"""
Jutawanpro - Documents / photos, cloud-backed via the agent's login.

Files live in the private Supabase Storage bucket 'docs'; metadata rows in the
'documents' table, linked to a listing by its Mudah external_id (related_ext),
with sort_order / is_cover / sha256 (duplicate guard) - see supabase/media.sql.
Desktop uploads go through here (Python holds the agent token); the phone PWA
uploads to Storage directly with its own token.

SECURITY: every value that ends up in a Storage path or a REST filter is
sanitised here - the frontend (and the synced data it shows) is not trusted.
"""
import base64
import os
import re
import shutil
import tempfile
import time
import urllib.parse
import urllib.request

from . import cloud_user as cu

MAX_BYTES = 15 * 1024 * 1024            # 15 MB per file (same limit as the bucket)
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
_EXT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
              ".pdf": "application/pdf"}
_TYPE_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}
# No segment may consist only of dots ("." / "..") - blocks path traversal.
_PATH_RE = re.compile(r"^property/(?!\.+/)[A-Za-z0-9._-]{1,80}/(?!\.+$)[A-Za-z0-9._-]{1,120}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
POST_ROOT = os.path.join(tempfile.gettempdir(), "JutawanPro")   # photos prepared for social posting


def _safe(name):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name or "file").strip(".")
    return name[-80:] or "file"


def _safe_ext(related_ext):
    """Listing key used as a folder name: no slashes, dots-only or traversal."""
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", str(related_ext or "")).strip("_")
    return s[:80] or "misc"


def _q(v):
    return urllib.parse.quote(str(v), safe="")


def list_documents(related_ext, related_type="property"):
    rtype = related_type if related_type in ("property", "owner") else "property"
    r = cu.get("documents?select=*&related_type=eq." + rtype + "&related_ext=eq." +
               _q(related_ext) + "&order=sort_order.asc,created_at.asc&limit=200")
    if not r.get("ok"):
        return r
    docs = r.get("data") or []
    for d in docs:
        sp = d.get("storage_path") or ""
        d["url"] = cu.storage_sign(sp, 3600) if _PATH_RE.match(sp) else None
    return {"ok": True, "documents": docs}


def _dup_error():
    return {"ok": False, "duplicate": True, "error": "This photo is already in this listing."}


def upload_document(related_ext, filename, content_type, b64data, sha256=None, sort_order=0, is_cover=False, related_type="property"):
    rtype = related_type if related_type in ("property", "owner") else "property"
    ctype = (content_type or "").split(";")[0].strip().lower()
    if not ctype:                       # some pickers send no type: infer from extension
        ctype = _EXT_TYPES.get(("." + str(filename or "").rsplit(".", 1)[-1]).lower(), "")
    if ctype not in ALLOWED_TYPES:
        return {"ok": False, "error": "Only JPG, PNG or WebP photos (or PDF documents) are allowed."}
    try:
        raw = base64.b64decode((b64data or "").split(",")[-1])
    except Exception:
        return {"ok": False, "error": "Bad file data."}
    if not raw:
        return {"ok": False, "error": "Empty file."}
    if len(raw) > MAX_BYTES:
        return {"ok": False, "error": "File is too large (max 15 MB)."}
    sha = str(sha256 or "").lower()
    sha = sha if _SHA_RE.match(sha) else None
    if sha:
        r = cu.get("documents?select=id&related_type=eq." + rtype + "&related_ext=eq." + _q(related_ext) + "&sha256=eq." + sha + "&limit=1")
        if r.get("ok") and r.get("data"):
            return _dup_error()
    base = re.sub(r"\.[^.]+$", "", _safe(filename)) or "file"
    objpath = "%s/%s/%d_%s.%s" % (rtype, _safe_ext(related_ext), int(time.time() * 1000), base[-50:], _TYPE_EXT[ctype])
    up = cu.storage_put(objpath, raw, ctype)
    if not up.get("ok"):
        return up
    try:
        order = int(sort_order or 0)
    except (TypeError, ValueError):
        order = 0
    row = {"name": base + "." + _TYPE_EXT[ctype], "storage_path": objpath, "related_type": rtype,
           "related_ext": str(related_ext)[:120], "uploaded_by": cu.me_id(), "sha256": sha,
           "size_bytes": len(raw), "mime_type": ctype, "sort_order": order, "is_cover": bool(is_cover)}
    ins = cu.insert("documents", row)
    if not ins.get("ok"):
        cu.storage_delete(objpath)      # roll back the orphaned file
        return _dup_error() if "23505" in str(ins.get("error")) else ins
    data = ins.get("data")
    doc = data[0] if isinstance(data, list) and data else data
    if doc:
        doc["url"] = cu.storage_sign(objpath, 3600)
    return {"ok": True, "document": doc}


def set_cover(doc_id):
    r = cu._req("POST", "rpc/set_listing_cover", {"p_doc": str(doc_id)})
    return {"ok": True} if r.get("ok") else r


def reorder(items):
    """items: [{"id": ..., "sort_order": n}, ...]"""
    for it in (items or [])[:200]:
        try:
            n = int(it.get("sort_order"))
        except (TypeError, ValueError, AttributeError):
            continue
        r = cu.patch("documents", "id=eq." + _q(it.get("id")), {"sort_order": n}, prefer="return=minimal")
        if not r.get("ok"):
            return r
    return {"ok": True}


def delete_document(doc_id, storage_path=None):
    """Row first: RLS returns nothing if this user may not delete it (uploader or admin)."""
    r = cu._req("DELETE", "documents?id=eq." + _q(doc_id), prefer="return=representation")
    if not r.get("ok"):
        return r
    rows = r.get("data") or []
    if not rows:
        return {"ok": False, "error": "Only the person who uploaded this photo, or an admin, can delete it."}
    path = rows[0].get("storage_path") or ""
    if _PATH_RE.match(path):
        cu.storage_delete(path)          # row is gone; a leftover file is found by the backup check
    return {"ok": True}


# ---------------------------------------------------------------- social posting
def _post_folder(listing_key):
    key = re.sub(r"[^A-Za-z0-9_-]+", "_", str(listing_key or "listing"))[:40] or "listing"
    return os.path.join(POST_ROOT, "Listing_" + key), key


def _cleanup_old(max_age_hours=24):
    """Remove our own prepared-photo folders older than a day (never anything else)."""
    if not os.path.isdir(POST_ROOT):
        return
    cutoff = time.time() - max_age_hours * 3600
    for name in os.listdir(POST_ROOT):
        p = os.path.join(POST_ROOT, name)
        if name.startswith("Listing_") and os.path.isdir(p) and os.path.getmtime(p) < cutoff:
            shutil.rmtree(p, ignore_errors=True)


def prepare_post_photos(related_ext, listing_key):
    """Download the listing photos (cover first, then the agent's order) into a temp
    folder as JutawanPro_Listing_<key>_01.jpg ... so they can be attached to a post.
    Cloud originals are never touched."""
    _cleanup_old()
    r = list_documents(related_ext)
    if not r.get("ok"):
        return r
    docs = [d for d in r.get("documents") or [] if (d.get("mime_type") or "image/").startswith("image/")
            and not str(d.get("storage_path", "")).lower().endswith(".pdf")]
    docs.sort(key=lambda d: (not d.get("is_cover"), d.get("sort_order") or 0))
    if not docs:
        return {"ok": False, "error": "This listing has no photos yet."}
    folder, key = _post_folder(listing_key)
    os.makedirs(folder, exist_ok=True)
    for f in os.listdir(folder):                      # replace an earlier batch (our files only)
        if f.startswith("Veltara_Listing_") or f.startswith("JutawanPro_Listing_"):
            try:
                os.remove(os.path.join(folder, f))
            except OSError:
                pass
    saved, failed = [], 0
    for i, d in enumerate(docs):
        url = d.get("url")
        if not url or not url.startswith("https://"):
            failed += 1
            continue
        ext = _TYPE_EXT.get(d.get("mime_type") or "", "") or os.path.splitext(d["storage_path"])[1].lstrip(".") or "jpg"
        name = "Veltara_Listing_%s_%02d.%s" % (key, i + 1, ext)
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                data = resp.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("too large")
            with open(os.path.join(folder, name), "wb") as fh:
                fh.write(data)
            saved.append(name)
        except Exception:
            failed += 1
    if not saved:
        return {"ok": False, "error": "Could not download the photos. Check your internet connection."}
    return {"ok": True, "folder": folder, "files": saved, "failed": failed}


def open_post_folder(listing_key):
    folder, _ = _post_folder(listing_key)
    if not os.path.isdir(folder):
        return {"ok": False, "error": "Prepare the photos first."}
    try:
        os.startfile(folder)  # noqa: S606 - only our own temp folder, path built here
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}
