"""Images (posters) a company gives for its ads: JPEG or PNG only, kept in the raw store by
digest with their size; uploaded to a Meta ad account only when an ad uses them
(meta_publish.py), Meta's image hash then kept per ad account so it is uploaded once."""

from __future__ import annotations

import base64
import struct
from typing import Any

from sqlalchemy import Engine, insert, select, update

from .db.models import CreativeAsset
from .meta_api import Meta
from .rawstore import RawStoreBackend

# Feed and Stories shapes Meta shows without cropping (width / height).
RATIOS = {"1:1": 1.0, "4:5": 0.8, "9:16": 9 / 16, "1.91:1": 1.91}
SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


class CreativeError(Exception):
    pass


def image_size(data: bytes) -> tuple[str, int, int]:
    """(mime, width, height) of a PNG or JPEG; CreativeError for anything else."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return "image/png", w, h
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in SOF:
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return "image/jpeg", w, h
            if marker == 0xD8 or 0xD0 <= marker <= 0xD7 or marker == 0x01 or marker == 0xFF:
                i += 2 if marker != 0xFF else 1
                continue
            i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    raise CreativeError("only a JPEG or PNG image is accepted")


def shape(width: int, height: int) -> str | None:
    """The Meta shape the image is (within 2%), else None."""
    r = width / height if height else 0
    return next((k for k, v in RATIOS.items() if abs(r - v) <= 0.02 * v), None)


def add(engine: Engine, raw: RawStoreBackend, organization_id: int, filename: str,
        data: bytes) -> dict[str, Any]:  # fmt: skip
    mime, w, h = image_size(data)
    if min(w, h) < 600:
        raise CreativeError(f"{w}x{h} is too small: at least 600 pixels on each side")
    digest = raw.put(data)
    with engine.begin() as c:
        cid = c.execute(insert(CreativeAsset).values(
            organization_id=organization_id, digest=digest, filename=filename, mime=mime,
            width=w, height=h, bytes=len(data)).returning(CreativeAsset.id)).scalar_one()
    out = {"id": cid, "filename": filename, "mime": mime, "width": w, "height": h,
           "bytes": len(data), "shape": shape(w, h)}  # fmt: skip
    if out["shape"] is None:
        out["warning"] = "not 1:1, 4:5, 9:16 or 1.91:1: Meta may crop it"
    return out


def listed(engine: Engine, organization_id: int) -> list[dict[str, Any]]:
    a = CreativeAsset
    with engine.connect() as c:
        rows = c.execute(select(a.id, a.filename, a.mime, a.width, a.height, a.bytes,
                                a.created_at).where(a.organization_id == organization_id)
                         .order_by(a.id)).mappings().all()  # fmt: skip
    return [{**r, "shape": shape(r["width"], r["height"])} for r in rows]


def owned(engine: Engine, organization_id: int, ids: set[int]) -> dict[int, Any]:
    a = CreativeAsset
    with engine.connect() as c:
        return {r.id: r for r in c.execute(select(a).where(
            a.organization_id == organization_id, a.id.in_(ids))).all()}  # fmt: skip


async def meta_hash(engine: Engine, raw: RawStoreBackend, meta: Meta, act: str,
                    asset: Any) -> str:  # fmt: skip
    """The image's hash in ad account ``act``, uploading it the first time."""
    if (asset.image_hashes or {}).get(act):
        return str(asset.image_hashes[act])
    data = raw.get(asset.digest)
    got = await meta.call("POST", f"{act}/adimages", "image", {
        "bytes": base64.b64encode(data).decode(), "name": asset.filename})  # fmt: skip
    image_hash = str(next(iter((got.get("images") or {}).values()))["hash"])
    with engine.begin() as c:
        current = c.execute(select(CreativeAsset.image_hashes).where(
            CreativeAsset.id == asset.id)).scalar_one() or {}
        c.execute(update(CreativeAsset).where(CreativeAsset.id == asset.id).values(
            image_hashes={**current, act: image_hash}))
    return image_hash
