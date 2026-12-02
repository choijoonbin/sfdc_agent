"""Synthetic sources shared by protocol, projection and mocked gateway tests."""

from copy import deepcopy
import json

from sfdc_agent.screen_analysis_protocol import catalog_entries, catalog_digest, source_sections_digest, screen_analysis_protocol_capability


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def observations(count=30):
    return {"schemaVersion": 1, "kind": "MCP_SUPPLEMENTAL_OBSERVATIONS", "facts": [
        {"nodeId": "7:1", "category": "variable-definition", "path": f"/variables/{index}/value",
         "value": f"원본 값 {index}", "status": "observed", "source": {
             "toolName": "get_variable_defs", "callIndex": 3, "callId": "synthetic-call",
             "fileKey": "SyntheticFile", "nodeId": "7:1", "outputSha256": "a" * 64,
             "format": "structuredContent", "documentPointer": "/structuredContent",
             "jsonPointer": f"/variables/{index}/value"}}
        for index in range(count)],
        "tools": [{"toolName": "get_variable_defs", "status": "indexed", "callCount": 1,
                   "factCount": count, "documents": [{"status": "indexed", "sourceSha256": "a" * 64}]},
                  {"toolName": "get_code_connect_map", "status": "raw-only", "callCount": 1,
                   "rawOnlyCallCount": 1, "factCount": 0, "documents": [{"status": "raw-only", "reason": "NON_ROOT_RAW_ONLY"}]}],
        "ambiguities": [{"nodeId": "7:1", "category": "variable-definition", "path": "/same", "factIndices": [0, 1]}],
        "coverage": {"partial": True, "completeAuthoredScene": False}}


def mcp_fields(count=30):
    context = {"schemaVersion": 1, "nodes": [{"id": "7:1", "type": "FRAME", "name": "Content"},
                                            {"id": "7:2", "type": "INSTANCE", "name": "조회"},
                                            {"id": "7:3", "type": "INSTANCE", "name": "입력"}],
               "actions": [{"kind": "search", "nodeId": "7:2"}],
               "inputControls": [{"nodeId": "7:3", "kind": "text"}],
               "mcpObservations": observations(count)}
    semantics = {
        "box": "Only the root is normalized to the comparison canvas origin. Nested metadataBounds are raw; their coordinate reference is unverified. Do not add parent offsets or use them as hard visual targets.",
        "name": "Layer label only. Visible text characters must come from original design context, never this label.",
        "coverage": "Partial geometry and hierarchy. Unobserved styles, component identity and behavior are not verified."}
    sections = [{"nodeId": "7:1", "text": '  {"tool":"get_design_context", "raw":"보존할 원본 C001 sourceRef"}\n'},
                {"nodeId": "7:1", "text": compact({"kind": "DERIVED_METADATA_GEOMETRY", "authored": False,
                                                   "semantics": semantics, "context": context})}]
    return {"fileKey": "SyntheticFile", "nodeId": "7:1", "name": "nextBssScreen7x1", "local": False,
            "sourceKind": "figma-mcp", "layoutDimensions": {"width": 640, "height": 480},
            "sourceContext": context, "sourceSections": sections, "capturedContext": [],
            "version": "1.9", "tokenDeclarations": "", "typographyGroups": [],
            "componentVariants": "Button: Filled, Ghost\n Text Input : Default\nButton: Outline\n알림: Default",
            "designReleaseId": "nextbss-1.9-" + "b" * 64}


def protocol_for(fields, correction=None):
    protocol = {**screen_analysis_protocol_capability(), "catalogDigest": catalog_digest(fields),
                "sourceSha256": source_sections_digest(fields), "catalog": catalog_entries(fields["componentVariants"]),
                "coverageTargets": [{"id": "T001", "nodeIds": ["7:2"], "basis": "action"},
                                    {"id": "T002", "nodeIds": ["7:3"], "basis": "input-control"}]}
    if correction is not None:
        protocol["correction"] = deepcopy(correction)
    return protocol
