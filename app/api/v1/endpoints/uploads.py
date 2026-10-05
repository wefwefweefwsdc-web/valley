import os
import uuid
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, UploadFile

from app.core.deps import AdminUser
from app.core.images import MAX_IMAGE_BYTES, validated_image_extension

router = APIRouter(prefix="/uploads", tags=["Uploads"])

UPLOAD_DIR = os.getenv("UPLOAD_DIR", "static/uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)


@router.post("/image")
async def upload_image(
    file: Annotated[UploadFile, File()],
    admin: AdminUser,
) -> dict[str, str]:
    """Upload a PNG, JPEG or WEBP image (max 5MB); the server picks the file name."""
    # Read one byte past the cap so an oversized upload is caught without reading it all
    content = await file.read(MAX_IMAGE_BYTES + 1)
    ext = validated_image_extension(content)

    filename = f"{uuid.uuid4()}.{ext}"
    file_path = os.path.join(UPLOAD_DIR, filename)

    try:
        with open(file_path, "wb") as buffer:
            buffer.write(content)
    except OSError as e:
        raise HTTPException(status_code=500, detail="Failed to save file") from e

    # Return URL (assuming static files are mounted at /static)
    return {"url": f"/static/uploads/{filename}"}
