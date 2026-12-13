"""GET /doc-image?prompt=...  -> the same photo docgen.py puts in the Word/PDF/Excel file.
The chat preview uses this so the Pixabay key stays on the server."""
from flask import Blueprint, Response, request

from docgen import fetch_image

doc_image_bp = Blueprint("doc_image", __name__)


@doc_image_bp.route("/doc-image", methods=["GET"])
def doc_image():
    jpg = fetch_image(request.args.get("prompt", ""))
    if not jpg:
        return Response("no picture", status=404)
    return Response(jpg, mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=86400, s-maxage=604800"})
