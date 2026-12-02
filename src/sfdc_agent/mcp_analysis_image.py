"""Analysis-only visual references bound to a collected MCP snapshot and attempt.

The screenshot is not an authored scene, a published component identity, or a
verified 1x export. Only the collector can register its bytes for a live job.
"""

import base64
from hashlib import sha256
import math
import re
import xml.etree.ElementTree as ET


_DIGEST = re.compile(r"^[a-f0-9]{64}$")


def register_mcp_analysis_source(context, snapshot):
    """Keep a small receipt on the attempt, never image bytes or OAuth state."""
    from .image_input import inspect_png, MAX_IMAGE_BYTES
    from .kiro_mcp import _metadata_root
    from .mcp_collection_recipe import collection_recipe, ENRICHED_RECIPE_ID

    context.mcp_analysis_image_source = None
    status = {"schemaVersion": 1, "status": "UNAVAILABLE"}
    snapshot.setdefault("provenance", {})["analysisVisualReference"] = status
    recipe = collection_recipe(ENRICHED_RECIPE_ID).pin()
    collection = snapshot["provenance"].get("collectionRecipe", {})
    if (not context.alive() or context.purpose != "screen" or not context.remote
            or getattr(context, "source_acquisition", None) != "MCP_ONLY"
            or snapshot.get("provider") != "figma-mcp" or not _DIGEST.fullmatch(snapshot.get("snapshotId", ""))
            or collection.get("status") != "PINNED" or any(collection.get(key) != value for key, value in recipe.items())):
        return
    root_calls = [call for call in snapshot.get("toolEvidence", []) if call.get("status") == "completed"
                  and not call.get("output", {}).get("isError")
                  and call.get("input", {}).get("fileKey") == context.file_key
                  and call.get("input", {}).get("nodeId") == context.node_id]
    dimensions, images = [], {}
    try:
        for call in root_calls:
            for block in call["output"].get("content", []):
                if call["name"] == "get_metadata" and block.get("type") == "text":
                    text = block.get("text", "")
                    if not isinstance(text, str) or "<!" in text or len(text) > 4 * 1024 * 1024:
                        continue
                    root = _metadata_root(text)
                    size = {key: float(root.attrib[key]) for key in ("width", "height")}
                    if root.attrib.get("id") == context.node_id and all(math.isfinite(n) and n > 0 for n in size.values()):
                        dimensions.append(size)
                if call["name"] == "get_screenshot" and block.get("type") == "image" and block.get("mimeType") == "image/png":
                    value = block.get("data")
                    if not isinstance(value, str) or len(value) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
                        raise ValueError
                    content = base64.b64decode(value, validate=True)
                    if base64.b64encode(content).decode() != value:
                        raise ValueError
                    width, height = inspect_png(content)
                    digest = sha256(content).hexdigest()
                    images[digest] = {"sha256": digest, "bytes": len(content), "width": width, "height": height}
        if not dimensions or any(size != dimensions[0] for size in dimensions) or len(images) != 1:
            raise ValueError
        receipt = {"schemaVersion": 1, "fileKey": context.file_key, "nodeId": context.node_id,
                   "snapshotId": snapshot["snapshotId"], "dimensions": dimensions[0], "collectionRecipe": recipe,
                   **next(iter(images.values()))}
    except (ValueError, KeyError, TypeError, OverflowError, ET.ParseError):
        return
    context.mcp_analysis_image_source = receipt
    status.update(status="READY", imageSha256=receipt["sha256"], revisionVerified=False, scaleVerified=False)


def validate_mcp_analysis_binding(evidence, binding, context):
    """A pre-review source receipt cannot substitute for generation approval."""
    source = evidence.get("analysisSourceReceipt")
    captured = getattr(context, "mcp_analysis_image_source", None)
    from .mcp_collection_recipe import collection_recipe, ENRICHED_RECIPE_ID
    if (not isinstance(source, dict) or not isinstance(captured, dict) or context is None
            or not context.alive() or context.purpose != "screen"
            or getattr(context, "source_acquisition", None) != "MCP_ONLY"
            or captured.get("collectionRecipe") != collection_recipe(ENRICHED_RECIPE_ID).pin()
            or evidence.get("local") is not False or evidence.get("sourceKind") != "figma-mcp"
            or evidence.get("reviewedAnalysis") is not None
            or set(source) != {"schemaVersion", "fileKey", "nodeId", "snapshotId", "sourceDigest", "dimensions", "imageSha256"}
            or type(source.get("schemaVersion")) is not int or source["schemaVersion"] != 1):
        raise ValueError("An MCP analysis image requires the live collector's source receipt.")
    for key in ("fileKey", "nodeId", "snapshotId", "dimensions"):
        if source.get(key) != captured.get(key):
            raise ValueError("The analysis image differs from the collected MCP source.")
    if (source["sourceDigest"] != captured["snapshotId"] or binding.analysisSourceDigest != captured["snapshotId"]
            or source["imageSha256"] != captured["sha256"] or binding.sha256 != captured["sha256"]
            or binding.sourceVersion != "mcp-snapshot:" + captured["snapshotId"]
            or binding.revisionVerified is not False or binding.scaleVerified is not False
            or evidence.get("layoutDimensions") != captured["dimensions"]):
        raise ValueError("The analysis image's snapshot, size or verification claim changed.")
    for key in ("fileKey", "nodeId", "width", "height", "bytes"):
        if getattr(binding, key) != captured[key]:
            raise ValueError("The analysis image's captured bytes changed.")
    for key in ("fileKey", "nodeId"):
        if evidence.get(key) != captured[key] or getattr(context, "file_key" if key == "fileKey" else "node_id", None) != captured[key]:
            raise ValueError("The analysis image belongs to a different execution.")
