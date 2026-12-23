"""Flyer agent — Ad Studio's Generic / Service / Webinar templates. Validates
the template's fields, writes the middle-artwork prompt, generates the
artwork through the active image-provider chain (same chain and
ProviderFailedError flow as agents/image_agent.py), composes the saved
header/footer, exact text and QR code around it
(skills/flyer_compositing_skill.py), and saves the final JPEG plus a JSON
record of the inputs under static/. The same saved file is what the
frontend previews, downloads and publishes.

sample() renders the template layout with placeholders and never calls a
model, so the frontend can show it on every tab switch or keystroke."""
import base64
import json
import os
import uuid
from datetime import datetime, timezone
from io import BytesIO

from ibex_api.modules.ad_studio.core.config import settings
from ibex_api.modules.ad_studio.core.flyer_templates import get_template, normalize_fields, validate_fields
from ibex_api.modules.ad_studio.core.image_models import load_config as load_image_config
from ibex_api.modules.ad_studio.skills.flyer_compositing_skill import build_artwork_prompt, compose_flyer
from ibex_api.modules.ad_studio.tools.attachment_tool import AttachmentError, prepare_attachments
from ibex_api.modules.ad_studio.tools.image_provider_tools import ProviderFailedError, edit_with_model, generate_background, generate_with_model

__all__ = ["AttachmentError", "FlyerValidationError", "ProviderFailedError", "generate_flyer",
           "generate_from_prompt", "sample"]


class FlyerValidationError(Exception):
    def __init__(self, field_errors):
        super().__init__("; ".join(field_errors.values()))
        self.field_errors = field_errors


def sample(template_name, raw_fields, scale=0.5):
    """The template's sample layout as a JPEG data URL (no AI call)."""
    get_template(template_name)
    values = normalize_fields(template_name, raw_fields)
    image, _ = compose_flyer(template_name, values, sample=True)
    if scale != 1:
        image = image.resize((int(image.width * scale), int(image.height * scale)))
    buf = BytesIO()
    image.save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def generate_flyer(template_name, raw_fields, campaign=None, static_dir="static", image_model=None):
    """Returns {"path", "prompt", "inputs", "provider"}. image_model (from
    Ad Studio's dropdown) uses that OpenAI model only; without it the active
    provider chain runs. Raises FlyerValidationError for bad input and
    ProviderFailedError when the active chain's model fails."""
    get_template(template_name)
    values = normalize_fields(template_name, raw_fields)
    errors = validate_fields(template_name, values)
    if errors:
        raise FlyerValidationError(errors)

    # Lay out the text first to learn the artwork slot's size.
    _, box = compose_flyer(template_name, values)
    aspect = (box[2] - box[0]) / (box[3] - box[1])
    config = load_image_config()
    prompt = build_artwork_prompt(template_name, values, campaign or {}, aspect, config)
    print(f"[flyer] {template_name} artwork {box[2] - box[0]}x{box[3] - box[1]}, prompt: {prompt[:160]}...")
    if image_model:
        # Chosen in Ad Studio's model dropdown: that model only, no fallback chain.
        artwork = generate_with_model(prompt, image_model, aspect=aspect)
    else:
        artwork = generate_background(prompt, config, aspect=aspect)
    provider = image_model or config.get("active_provider", "openai_image")

    flyer, _ = compose_flyer(template_name, values, artwork=artwork)
    os.makedirs(static_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc)
    name = f"flyer_{template_name}_{stamp:%Y%m%d%H%M%S}_{uuid.uuid4().hex[:6]}"
    path = os.path.join(static_dir, f"{name}.jpg")
    flyer.save(path, "JPEG", quality=95)
    with open(os.path.join(static_dir, f"{name}.json"), "w", encoding="utf-8") as f:
        json.dump({"template": template_name, "inputs": values, "prompt": prompt,
                   "provider": provider,
                   "created_at": stamp.isoformat()}, f, indent=2)
    print(f"[flyer] saved -> {path}")
    return {"path": path.replace(os.sep, "/"), "prompt": prompt, "inputs": values, "provider": provider}


def _reference_prompt(prompt: str, names: list) -> str:
    """The user's prompt word for word, then the attached images listed in
    the order the model receives them, so the prompt can refer to each one
    by file name or by what it shows."""
    if not names:
        return prompt
    listing = "\n".join(f"{i}. {name}" for i, name in enumerate(names, 1))
    return (f"{prompt}\n\nAttached reference images, in order:\n{listing}\n"
            "Use the attached images as the prompt describes; where an image is mentioned by file name or by what "
            "it shows (logo, QR code, header, footer, photo, product), include it in the design. Keep logos, QR "
            "codes and any text in them as faithful to the originals as possible.")


def generate_from_prompt(prompt, attachments=None, static_dir="static", image_model=None):
    """Ad Studio's Generic playground: the user's own prompt plus optional
    attached images (ZIPs unpacked) as references. Without attachments the
    prompt goes to the image model as it is; with them, to the edits
    endpoint with the images listed after the prompt. The result fills the
    whole Generic (blank) canvas and is saved like any flyer. Returns
    {"path", "prompt", "provider", "references"}; raises AttachmentError
    for unusable attachments."""
    prompt = (prompt or "").strip()
    if not prompt:
        raise AttachmentError("Describe the image you want.")
    images = prepare_attachments(attachments or [])
    model = image_model or settings.openai_image_model
    names = [name for name, _ in images]
    full_prompt = _reference_prompt(prompt, names)
    print(f"[playground] {model}, {len(images)} reference image(s), prompt: {prompt[:160]}...")
    artwork = edit_with_model(full_prompt, images, model) if images else generate_with_model(full_prompt, model)

    flyer, _ = compose_flyer("generic", normalize_fields("generic", {}), artwork=artwork)
    os.makedirs(static_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc)
    name = f"flyer_generic_{stamp:%Y%m%d%H%M%S}_{uuid.uuid4().hex[:6]}"
    path = os.path.join(static_dir, f"{name}.jpg")
    flyer.save(path, "JPEG", quality=95)
    with open(os.path.join(static_dir, f"{name}.json"), "w", encoding="utf-8") as f:
        json.dump({"template": "generic", "mode": "playground", "prompt": full_prompt, "references": names,
                   "provider": model, "created_at": stamp.isoformat()}, f, indent=2)
    print(f"[playground] saved -> {path}")
    return {"path": path.replace(os.sep, "/"), "prompt": full_prompt, "provider": model, "references": names}
