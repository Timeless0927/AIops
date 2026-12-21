"""Controlled image bytes and native input data, independent of attachment adapters."""

import base64
import hashlib


# 1x1 RGB PNG; attachment consumers perform their real decoder check.
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")


def image_attachment():
    return {"kind": "image", "attachment_id": "file", "filename": "screen.png", "content_type": "image/png",
            "sha256": hashlib.sha256(PNG).hexdigest(), "data": base64.b64encode(PNG).decode()}
