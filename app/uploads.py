"""Validated local image storage for development uploads."""
from io import BytesIO
import os
from pathlib import Path
from uuid import uuid4

from flask import current_app, url_for
from PIL import Image, UnidentifiedImageError


MAX_IMAGE_BYTES = 4 * 1024 * 1024
SUPPORTED_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}


def save_uploaded_image(upload, category):
    if not upload or not upload.filename:
        return None
    data = upload.stream.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Images must be 4 MB or smaller.")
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
    if os.getenv("BLOB_STORE_ID") or os.getenv("VERCEL") == "1":
        if not os.getenv("BLOB_STORE_ID"):
            raise ValueError("Connect the Vercel Blob store to this project before uploading images.")
        try:
            from vercel.blob import sync as blob

            uploaded = blob.put_blob(
                f"uploads/{category}/{filename}",
                data,
                access="public",
                content_type=f"image/{image_format.lower()}",
                add_random_suffix=True,
            )
        except Exception as error:
            current_app.logger.error("Vercel Blob upload failed (%s).", type(error).__name__)
            raise ValueError("Image upload failed. Check the Vercel Blob project connection and try again.") from None
        return uploaded.url

    folder = Path(current_app.static_folder) / "uploads" / category
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_bytes(data)
    return url_for("static", filename=f"uploads/{category}/{filename}")
