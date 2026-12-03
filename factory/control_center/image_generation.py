"""Model-selected image generation; no task-specific prompts or model shortlist."""
import base64
import hashlib
import io
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

API = "https://openrouter.ai/api/v1/images"

IMAGE_PROTOCOL = """
Image production is available when the original owner requested an image (not just a plan).
Choose the image model yourself from the live catalogue; do not assume a remembered model exists.
Actions:
{"action":"image_models"} lists current models.
{"action":"image_models","model":"catalogue id"} returns current endpoints, capabilities and cost bounds.
{"action":"generate_image","model":"catalogue id","provider":"endpoint provider_tag","prompt":"your instruction","reason":"why this model fits"}
Generate one image per call. Do not generate just to research or quote prices. No purchases or subscriptions.
Money matters: the factory exists to cost less than paid subscriptions. Compare one_image_upper_usd of several
suitable models and choose the CHEAPEST one that can deliver the requested quality; name the price and the
cheaper alternatives you rejected in "reason". The factory refuses any image above the owner's per-image limit.
Use the tool's returned artifact_id in finish.artifacts (a list); preserve these IDs through assembly.
Successful images are delivered to the owner in chat immediately; do not regenerate an existing success.
An image receipt proves a file was generated, not that anyone visually verified its content.
"""

def endpoint_quote(endpoint):
    """Bound default one-image requests without guessing token/megapixel usage."""
    rows = endpoint.get("pricing")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Endpoint has no confirmed prices")
    variants = {}
    for row in rows:
        cost = Decimal(str(row["cost_usd"]))
        if not cost.is_finite() or cost < 0:
            raise ValueError("Invalid image price")
        if cost == 0:
            continue
        if row.get("billable") != "output_image" or row.get("unit") != "image":
            raise ValueError("This endpoint needs a usage bound not yet supported; choose a fixed per-image endpoint")
        variant = str(row.get("variant") or "default")
        variants[variant] = variants.get(variant, Decimal(0)) + cost
    # Default resolution can vary; reserve the most expensive advertised tier.
    return max(variants.values(), default=Decimal(0))

class ImageGeneration:
    DEFAULT_MAX_IMAGE_USD = Decimal("0.05")

    def __init__(self, folder, fetch, key, ledger, save, emit, *, paid=False, max_image_usd=None):
        self.max_image_usd = Decimal(str(max_image_usd)) if max_image_usd is not None else self.DEFAULT_MAX_IMAGE_USD
        self.folder = Path(folder)
        self.fetch, self.key, self.ledger = fetch, key, ledger
        self.save, self.emit, self.paid = save, emit, paid
        self.models = {}
        self.artifacts = {}
        self.attempts = 0

    def catalogue(self, model=None):
        if model is None:
            raw = self.fetch(API + "/models")
            self.save("image-catalogue.json", raw)
            self.models = {m["id"]: m for m in raw.get("data", [])
                           if isinstance(m.get("id"), str)
                           and "image" in m.get("architecture", {}).get("output_modalities", [])}
            return {"models": [{"id": m["id"], "name": m.get("name"),
                        "description": m.get("description"), "created": m.get("created"),
                        "supported_parameters": m.get("supported_parameters")} for m in self.models.values()],
                    "pricing": "Inspect candidate endpoints with image_models(model).",
                    "paid_allowed": self.paid}
        if model not in self.models:
            raise ValueError("Select an ID from image_models first")
        if not re.fullmatch(r"[a-zA-Z0-9._:/-]+", model):
            raise ValueError("Invalid image model ID")
        raw = self.fetch(API + "/models/" + quote(model, safe="/:") + "/endpoints")
        self.save("image-endpoints-" + hashlib.sha256(model.encode()).hexdigest()[:12] + ".json", raw)
        result = []
        for endpoint in raw.get("endpoints", []):
            record = {k: endpoint.get(k) for k in ("provider_tag", "supported_parameters", "pricing")}
            try:
                bound = endpoint_quote(endpoint)
                record["one_image_upper_usd"] = str(bound)
                record["call_allowed"] = bool(endpoint.get("provider_tag")) and (self.paid or bound == 0)
            except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
                record["call_allowed"] = False
                record["reason"] = str(exc)
            result.append(record)
        return {"model": model, "endpoints": result}

    def run(self, action):
        if action["action"] == "image_models":
            return self.catalogue(action.get("model"))
        mid, provider = action.get("model"), action.get("provider")
        prompt, reason = action.get("prompt"), action.get("reason")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000:
            raise ValueError("Image prompt must contain 1..16000 characters")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Record the model-selection reason")
        spec = {"model": mid, "provider": provider, "prompt": prompt}
        signature = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
        for artifact in self.artifacts.values():
            if artifact["request_sha256"] == signature:
                return artifact
        if self.attempts >= 3:
            raise ValueError("Three image attempts used; report the existing result or blocker")
        info = self.catalogue(mid)  # Recheck price immediately before a request.
        endpoint = next((e for e in info["endpoints"] if e["provider_tag"] == provider and e["call_allowed"]), None)
        if endpoint is None:
            raise ValueError("Selected endpoint is not approved or cannot be bounded. Current endpoint evidence: " + json.dumps(info, ensure_ascii=False))
        from PIL import Image
        Image.init()  # Check local delivery BEFORE billing.
        amount = Decimal(endpoint["one_image_upper_usd"])
        if amount > self.max_image_usd:
            # Hard rule in code: the agent cannot buy an image above the owner's limit.
            self.emit("director.image.refused", {"model": mid, "provider": provider,
                      "upper_usd": str(amount), "limit_usd": str(self.max_image_usd)})
            raise ValueError("Image costs up to $" + str(amount) + " — above the owner's per-image limit $"
                             + str(self.max_image_usd) + ". Choose a cheaper image model.")
        reservation = self.ledger.reserve(amount, "image_generation")
        self.attempts += 1
        aid = "image-" + str(self.attempts).zfill(3)
        payload = {"model": mid, "prompt": prompt, "n": 1, "response_format": "b64_json",
                   "provider": {"only": [provider], "allow_fallbacks": False}}
        self.save(aid + "-request.json", {"payload": payload, "selection_reason": reason,
            "reservation_id": reservation, "upper_usd": str(amount), "request_sha256": signature})
        self.emit("director.image.selected", {"model": mid, "provider": provider, "reason": reason,
                                             "reserved_upper_usd": str(amount)})
        # No retry after an uncertain response: its full reservation remains charged.
        response = self.fetch(API, payload, self.key, timeout=180)
        rows = response.get("data")
        metadata = {k: v for k, v in response.items() if k != "data"}
        self.save(aid + "-response.json", {**metadata, "image_count": len(rows) if isinstance(rows, list) else None})
        if response.get("id"):
            self.ledger.settle(reservation, response)
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError("Provider did not return exactly one image")
        encoded = rows[0].get("b64_json")
        if not isinstance(encoded, str) or len(encoded) > 11_000_000:
            raise ValueError("Provider returned no bounded inline image")
        data = base64.b64decode(encoded, validate=True)
        raw_path = self.folder / (aid + ".provider-bytes")
        with raw_path.open("xb") as raw_file:
            raw_file.write(data)
        raw_path.chmod(0o600)  # Keep paid bytes even if local validation fails.
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in ("PNG", "JPEG", "WEBP") or image.width * image.height > 40_000_000:
                raise ValueError("Unsupported image format or dimensions")
            fmt, dimensions = image.format, list(image.size)
            image.verify()
        ext = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[fmt]
        path = self.folder / (aid + "." + ext)
        with path.open("xb") as file:
            file.write(data)
        path.chmod(0o600)
        record = {"artifact_id": aid, "filename": path.name, "sha256": hashlib.sha256(data).hexdigest(),
                  "size_bytes": len(data), "mime_type": "image/" + {"JPEG": "jpeg"}.get(fmt, fmt.lower()),
                  "dimensions": dimensions, "model": mid, "provider": provider,
                  "request_sha256": signature, "usage": response.get("usage"),
                  "reservation_id": reservation, "visual_review": False}
        self.artifacts[aid] = record
        self.save("generated-images.json", list(self.artifacts.values()))
        self.emit("director.image.generated", record)
        return record

    def validate(self, answer):
        ids = answer.get("artifacts", [])
        if not isinstance(ids, list) or any(not isinstance(a, str) or a not in self.artifacts for a in ids):
            raise ValueError("finish.artifacts must name existing generated artifact IDs")
        for aid in ids:
            row = self.artifacts[aid]
            if hashlib.sha256((self.folder / row["filename"]).read_bytes()).hexdigest() != row["sha256"]:
                raise ValueError("Generated artifact changed")
        return answer
