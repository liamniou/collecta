"""Saved copies of the post images / video frames in which titles were seen."""
import hashlib
import io
import os

from PIL import Image

from . import config
from .models import Match

_MAX_SIDE = 1080


def save(path: str) -> str:
    """Store a compact JPEG copy and return its file name, or "" if the image is unreadable."""
    try:
        img = Image.open(path).convert("RGB")
        img.thumbnail((_MAX_SIDE, _MAX_SIDE))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        # Content-addressed: titles sharing a frame, and lists copied into another, share one file.
        name = hashlib.sha256(buf.getvalue()).hexdigest()[:24] + ".jpg"
        os.makedirs(config.FRAMES_DIR, exist_ok=True)
        dest = os.path.join(config.FRAMES_DIR, name)
        if not os.path.exists(dest):
            with open(dest, "wb") as fh:
                fh.write(buf.getvalue())
        return name
    except OSError as exc:
        print(f"[frames] could not save {path}: {exc}")
        return ""


def delete_unused(session, names: set[str]) -> None:
    """Delete those of `names` that no remaining match refers to."""
    used = {n for (n,) in session.query(Match.evidence_image).filter(Match.evidence_image.in_(names))}
    for name in names - used:
        try:
            os.remove(os.path.join(config.FRAMES_DIR, name))
        except FileNotFoundError:
            pass
