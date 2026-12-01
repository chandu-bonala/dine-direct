"""Validated local image storage for development uploads."""
from io import BytesIO
import os
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import quote
from uuid import uuid4

from flask import current_app, url_for
from PIL import Image, UnidentifiedImageError


MAX_IMAGE_BYTES = 5 * 1024 * 1024
SUPPORTED_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}


def save_uploaded_image(upload, category):
    if not upload or not upload.filename:
        return None
    data = upload.stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Images must be 5 MB or smaller.")
    try:
        image = Image.open(BytesIO(data))
        if image.width * image.height > 40_000_000:
            raise ValueError("Images must be 40 megapixels or smaller.")
        image.verify()
        image_format = image.format
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise ValueError("Upload a valid JPG, PNG, or WebP image.") from None
    if image_format not in SUPPORTED_FORMATS:
        raise ValueError("Upload a JPG, PNG, or WebP image.")

    filename = f"{uuid4().hex}{SUPPORTED_FORMATS[image_format]}"
    bucket_name = os.getenv("FIREBASE_STORAGE_BUCKET")
    if bucket_name:
        from firebase_admin import storage

        object_name = f"uploads/{category}/{filename}"
        token = token_urlsafe(32)
        blob = storage.bucket(bucket_name).blob(object_name)
        blob.metadata = {"firebaseStorageDownloadTokens": token}
        blob.upload_from_string(data, content_type=f"image/{image_format.lower()}")
        return (
            "https://firebasestorage.googleapis.com/v0/b/"
            f"{bucket_name}/o/{quote(object_name, safe='')}?alt=media&token={token}"
        )

    if os.getenv("VERCEL") == "1":
        raise ValueError("Image uploads are unavailable until Firebase Storage is configured.")

    folder = Path(current_app.static_folder) / "uploads" / category
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_bytes(data)
    return url_for("static", filename=f"uploads/{category}/{filename}")
