#!/bin/sh
# Railway mounts volumes root-owned, so the writable dirs must be created and
# chowned as root before dropping to the unprivileged app user.
set -e

UPLOAD_DIR="${UPLOAD_DIR:-/app/static/uploads}"
OCR_UPLOAD_DIR="${OCR_UPLOAD_DIR:-/app/ocr_uploads}"

mkdir -p "$UPLOAD_DIR" "$OCR_UPLOAD_DIR"
chown -R appuser:appuser "$UPLOAD_DIR" "$OCR_UPLOAD_DIR" || true

exec gosu appuser "$@"
