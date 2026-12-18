"""Pluggable embedding providers for hybrid memory retrieval (stdlib-only default)."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

_WORD_RE = re.compile(r"\w+", re.UNICODE)


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Protocol for pluggable text embedding providers."""

    dimensions: int

    def embed(self, text: str) -> tuple[float, ...]: ...


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Return a signed cosine score without overflowing extreme finite vectors.

    Scaling each vector before calculating its norm keeps values such as
    ``1e308`` and the smallest subnormal floats meaningful. Non-finite input is
    not a usable embedding and produces a neutral score so lexical retrieval can
    still proceed.
    """
    if len(a) != len(b) or not a:
        return 0.0
    try:
        a_scale = max(abs(float(value)) for value in a)
        b_scale = max(abs(float(value)) for value in b)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(a_scale) or not math.isfinite(b_scale):
        return 0.0
    if a_scale == 0.0 or b_scale == 0.0:
        return 0.0

    scaled_a = [float(value) / a_scale for value in a]
    scaled_b = [float(value) / b_scale for value in b]
    dot = math.fsum(x * y for x, y in zip(scaled_a, scaled_b, strict=True))
    norm_a = math.sqrt(math.fsum(x * x for x in scaled_a))
    norm_b = math.sqrt(math.fsum(y * y for y in scaled_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


class DeterministicHashEmbedding:
    """Zero-dependency, deterministic L2-normalized feature-hashing embedding."""

    def __init__(self, dimensions: int = 128) -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be positive")
        self.dimensions = dimensions

    def embed(self, text: str) -> tuple[float, ...]:
        vec = [0.0] * self.dimensions
        tokens = _WORD_RE.findall(text.lower())
        if not tokens:
            return tuple(vec)
        # Unigrams + character trigrams for subword robustness
        features: list[str] = list(tokens)
        for tok in tokens:
            if len(tok) >= 3:
                for i in range(len(tok) - 2):
                    features.append(f"#{tok[i:i+3]}")
        for feat in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return tuple(vec)
