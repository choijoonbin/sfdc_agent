"""Declared transport capabilities and bounded reproducibility receipts."""

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path


_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,159}$")
_PROVIDERS = frozenset({"kiro", "openai", "azure"})


def model_identifier(value):
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def provider_capabilities(provider: str, *, image_verified=False, strict_schema=False) -> dict:
    """Describe implemented transports, never infer a model's image support.

    Only a verified image-read receipt enables images on a Kiro result. A
    vision-capable model name never implicitly enables a transport or delivery.
    """
    if provider not in _PROVIDERS:
        raise ValueError("Unknown model provider.")
    verified = provider == "kiro" and image_verified is True
    return {"structuredText": True, "images": verified, "jsonObject": True,
            "strictSchema": provider in {"openai", "azure"} and strict_schema is True,
            "imageInputStatus": ("read-verified" if verified else "requires-bound-reference") if provider == "kiro" else "not-enabled"}


def response_contract_receipt(entry_point: str, request_format: str, *, schema=None,
                              status="prepared", support="not-enabled") -> dict:
    """Record request mechanics only; no source, prompt or response content.

    A JSON schema can constrain an outer object, including strings containing
    LWC files. It does not prove ownership, behavior, accessibility or pixels.
    """
    if entry_point not in {"complete", "complete_rendered"} or request_format not in {"prompt", "json_object", "json_schema"}:
        raise ValueError("Unknown response contract.")
    if status not in {"prepared", "submitted", "completed", "failed"}:
        raise ValueError("Unknown response status.")
    if support not in {"not-enabled", "implemented-format", "operator-declared-model-api"}:
        raise ValueError("Unknown response support profile.")
    result = {"schemaVersion": 1, "entryPoint": entry_point, "requestFormat": request_format,
              "strictSchemaRequested": request_format == "json_schema", "status": status,
              "support": support, "semanticValidation": "not-certified", "visualValidation": "not-certified"}
    if schema is not None:
        result["schemaSha256"] = hashlib.sha256(json.dumps(schema, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return result


def provider_receipt(provider: str, configured_model=None, reported_model=None, *, cli=None,
                     response_contract=None) -> dict:
    receipt = {"schemaVersion": 1, "provider": provider,
               "configuredModel": model_identifier(configured_model),
               "reportedModel": model_identifier(reported_model),
               "modelSelection": "provider-managed" if provider == "kiro" else "configured",
               "capabilities": provider_capabilities(provider, strict_schema=isinstance(response_contract, dict)
                   and response_contract.get("requestFormat") == "json_schema"
                   and response_contract.get("strictSchemaRequested") is True
                   and response_contract.get("status") == "completed")}
    if isinstance(cli, dict):
        receipt["cli"] = cli
    if isinstance(response_contract, dict):
        receipt["responseContract"] = dict(response_contract)
    return receipt


@lru_cache(maxsize=8)
def _executable_digest(path, size, modified):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def cli_identity(binary: str) -> dict:
    """Identify the launched bytes without an extra CLI process or local paths."""
    path = Path(binary)
    identity = {"name": path.name, "version": None, "versionStatus": "unreported"}
    try:
        info = path.stat()
        identity["executableSha256"] = _executable_digest(str(path), info.st_size, info.st_mtime_ns)
    except OSError:
        identity["identityStatus"] = "unavailable"
    return identity


def reported_stream_model(body: bytes):
    """Retain only an explicitly reported model ID, never model output text."""
    for line in reversed(body.splitlines()):
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        data = event.get("data") if isinstance(event, dict) else None
        if isinstance(data, dict) and event.get("type") == "runFinished":
            return model_identifier(data.get("modelId") or data.get("model"))
    return None
