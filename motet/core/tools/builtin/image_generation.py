"""
Motet - Image Generation Tool

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-09

Description:
    Agent-facing built-in tool for image generation and editing. Wraps the distributed
    `core.image_generation` command so agentic loops can generate images from a text prompt,
    or edit existing images (`source_image_artifact_ids`: an attached photo, an image made
    earlier) following the prompt, e.g. redraw a photo as a cartoon.
    Generated images are stored as artifacts (ArtifactKind.GENERATED_IMAGE) and returned as
    artifact IDs / canonical MediaParts. presentation.observation_media=image lets the
    agentic loop attach those parts as a vision sidecar on the next model step.

Dependencies:
    - pydantic: Tool parameter schema validation
    - ToolRegistry: Built-in tool registration
    - core.image_generation: Distributed image-generation command

Usage:
    Tool call: core.image_generation({"prompt": "a watercolor fox in a misty forest"})
    Tool call: core.image_generation({"prompt": "redraw this photo as a cartoon",
                                      "source_image_artifact_ids": ["<attached photo's artifact_id>"]})

Notes:
    - Provider/model routing follows precedence; capability-gated on image generation.
    - The tool is capability-gated by the command, which fails fast on text-only models.
    - Source images are read as the person the call runs for (their own, or shared with the
      project); a bundle running the tool with sources needs `artifacts: read`.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from ..registry import ToolRegistry
from motet.core.commands.context import get_motet_context_optional


class ImageGenerationParams(BaseModel):
    """Parameters for generating one or more images from a text prompt."""

    prompt: str = Field(..., description="Text description of the image(s) to generate.")
    n: int = Field(default=1, ge=1, le=4, description="Number of images to generate.")
    size: Optional[str] = Field(
        default=None,
        description="Optional image size as WIDTHxHEIGHT or 'auto' (e.g. '1024x1024').",
    )
    quality: Optional[str] = Field(
        default=None,
        description="Optional. Rendering quality: 'low', 'medium', 'high' or 'auto' on every image model; gpt-image-2.6 also takes 'xhigh' and 'max'. Each step up costs more. A request that names none is drawn at 'medium'.",
    )
    complexity: Optional[str] = Field(
        default=None,
        description="Optional: how much the model plans the image before drawing it ('low', 'medium' or 'high').",
    )
    source_image_artifact_ids: Optional[List[str]] = Field(
        default=None,
        max_length=4,
        description=(
            "Artifact IDs of existing images to edit instead of drawing from scratch, such as a photo "
            "the user attached (its artifact_id on the attachment label) or an image this tool made "
            "earlier. The prompt then says what to change, e.g. 'redraw this photo as a cartoon'."
        ),
    )


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """Execute image generation and return stored artifact IDs / MediaParts."""

    parsed = ImageGenerationParams(**(params or {}))
    motet = get_motet_context_optional()
    if motet is None:
        return {
            "status": "error",
            "error": "Motet context is required to generate images",
            "artifact_ids": [],
            "media": [],
        }

    from motet.core.commands.command_data_classes import ImageGenerationData
    from motet.core.commands.builtin.model import image_generation

    result = motet.do(
        image_generation,
        data=ImageGenerationData(
            prompt=parsed.prompt,
            n=parsed.n,
            size=parsed.size,
            quality=parsed.quality,
            complexity=parsed.complexity,
            input_image_artifact_ids=parsed.source_image_artifact_ids or None,
        ),
    )
    if not isinstance(result, dict):
        result = {}

    return {
        "status": "ok",
        "prompt": parsed.prompt,
        "image_count": result.get("image_count", len(result.get("artifact_ids", []) or [])),
        "edited_from": result.get("edited_from", []),
        "artifact_ids": result.get("artifact_ids", []),
        "media": result.get("media", []),
        "provider": result.get("provider"),
        "model_name": result.get("model_name"),
    }


def _format_observation(result: Dict[str, Any]) -> str:
    status = result.get("status", "unknown")
    count = int(result.get("image_count") or 0)
    model = result.get("model_name") or "image-model"
    edited = len(result.get("edited_from") or [])
    source = f", edited_from={edited}" if edited else ""
    return f"image_generation(status={status}, images={count}, model={model}{source})"


def register(registry: ToolRegistry) -> None:
    registry.register(
        name="core.image_generation",
        description=(
            "Generate one or more images from a text prompt, or edit existing images. Use when the user "
            "asks to create, draw, render, or illustrate an image, or to change one: restyle a photo "
            "(cartoon, watercolor), add or remove something, or combine images. To edit, pass the "
            "images' artifact IDs in source_image_artifact_ids and say in the prompt what to change. "
            "Returns stored image artifact IDs. To display a "
            "generated image to the user, embed each returned artifact_id in your reply as a "
            "Markdown image using the artifact URI scheme, e.g. ![a blue cat](artifact:<artifact_id>). "
            "The chat surface resolves artifact: image links to the stored image. Do NOT paste base64 "
            "or invent an http URL; always reference images by their artifact_id."
        ),
        func=run,
        tool_schema=ImageGenerationParams,
        category="media",
        observation_formatter=_format_observation,
        default_timeout_seconds=120.0,
        suggested_max_calls=3,
        cost_class="high",
        keywords=[
            "image",
            "images",
            "generate image",
            "create image",
            "draw",
            "illustration",
            "picture",
            "render",
            "art",
            "dall-e",
            "gpt-image",
            "edit image",
            "cartoon",
            "restyle",
        ],
        presentation={"activity": "Creating an image", "observation_media": "image"},
    )


__all__ = ["ImageGenerationParams", "register", "run"]
