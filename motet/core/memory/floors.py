"""
Motet - Memory similarity floors, per embedding model

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    The cosine floors memory reads against: where a vector hit counts as a
    recall, where a fact is close enough to a forget description, where the
    weak-match relaxation applies, where a transcript record answers a
    conversation search, and where an event anchor matches a fact. Cosines
    sit on a scale the embedding model decides (EmbeddingGemma 2 scores an
    unrelated pair near 0.6 and a related one near 0.85), so each floor is
    held per model and the stack's model picks the set. The values come from
    the memory evaluation for that model; a model with no set cannot be the
    stack's model.

Dependencies:
    - motet.core.config: ``Config.embedding_model`` names the set

Usage:
    from motet.core.memory.floors import floors

    if similarity >= floors().recall_min_similarity: ...

Notes:
    - ``floors()`` reads the configured model once per model name and
      memoizes the set; ``floors_for(model)`` answers for any known model.
    - A floor a caller passes explicitly (``hybrid_retrieve(min_similarity=…)``)
      wins over the model's; the evaluation and forget-by-description do so.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, Optional


@dataclass(frozen=True)
class Floors:
    """One embedding model's cosine floors (see the module description)."""

    recall_min_similarity: float
    forget_min_similarity: float
    forget_match_margin: float  # a forget by description deletes every match within this of the best
    weak_match_below: float
    weak_match_min_similarity: float
    search_min_similarity: float
    search_min_score: float
    anchor_min_similarity: float


FLOORS_BY_MODEL: Dict[str, Floors] = {
    # Set by the memory evaluation against EmbeddingGemma 2 (2026-10-21): a question scores 0.80 to 0.85 against
    # the fact that answers it directly, 0.58 to 0.74 against a person's unrelated facts, and up to 0.76 against
    # a near miss (a cat fact for "my dog's name"); the fused score a weak match is judged by (cosine 0.65,
    # keywords 0.25, entities 0.10) moves with the cosine; a forget description scores 0.93 against the fact it
    # names and 0.84 against that subject's other value, so a forget deletes within 0.05 of its best match.
    "google/embeddinggemma-2": Floors(
        recall_min_similarity=0.77, forget_min_similarity=0.78, forget_match_margin=0.05,
        weak_match_below=0.60, weak_match_min_similarity=0.70,
        search_min_similarity=0.74, search_min_score=0.52, anchor_min_similarity=0.74,
    ),
}


def floors_for(model: str) -> Floors:
    """The floors of ``model``; a model with no set raises (it cannot be the stack's model)."""
    try:
        return FLOORS_BY_MODEL[model]
    except KeyError as exc:
        raise ValueError(f"no memory similarity floors for embedding model {model!r}; "
                         f"add a set to motet.core.memory.floors.FLOORS_BY_MODEL from the memory evaluation") from exc


@lru_cache(maxsize=8)
def _for_configured(model: str) -> Floors:
    return floors_for(model)


def floors(model: Optional[str] = None) -> Floors:
    """The floors of the stack's model (``Config.embedding_model``), or of ``model`` when given."""
    if model is None:
        from motet.core.config import get_config

        model = get_config().embedding_model
    return _for_configured(model)


__all__ = ["FLOORS_BY_MODEL", "Floors", "floors", "floors_for"]
