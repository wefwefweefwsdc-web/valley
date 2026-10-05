"""Checks for images that users upload and the site then serves from /static."""

from fastapi import HTTPException, status

MAX_IMAGE_BYTES = 5 * 1024 * 1024

ALLOWED_IMAGES = "PNG, JPEG or WEBP"


def sniff_image_extension(content: bytes) -> str | None:
    """The extension for PNG, JPEG or WEBP bytes, judged by their magic number.

    The browser-supplied filename and content type are never trusted: an SVG or HTML
    file served from our origin would run script (stored XSS).
    """
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    return None


def validated_image_extension(content: bytes) -> str:
    """The server-chosen extension for an upload, or a 400 if it isn't an allowed image."""
    if len(content) > MAX_IMAGE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Image too large (max 5MB)"
        )
    ext = sniff_image_extension(content)
    if ext is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"The image must be a {ALLOWED_IMAGES} file",
        )
    return ext
