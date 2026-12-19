from __future__ import annotations

import hashlib
import math
import re
from abc import ABC, abstractmethod
from typing import Optional, Sequence

from src.search.config import SearchConfig

# Embedding backends for the local semantic search engine.
#
# The default ``HashingEmbedder`` is pure stdlib: deterministic, dependency-free
# and fully offline. The optional ``SentenceTransformersEmbedder`` upgrades
# semantic quality when sentence-transformers and model weights are installed
# separately. Both embedders
# return L2-normalized vectors so cosine similarity works across backends.


class EmbeddingUnavailableError(RuntimeError):
    """Raised when a requested embedding backend cannot be loaded."""


_STOPWORDS = frozenset(
    """
    a an and are as at be but by for from has have he her his i if in into is it
    its me my no not of on or our she so that the their them there they this to
    too up us was we what when where which who why will with you your about
    after before between during only other some such than then these those
    through under very while
    """.split()
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


class Embedder(ABC):
    """Base contract for local embedders (text -> normalized vectors)."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Stable identifier of this embedder (used in the embedding cache)."""

    @property
    @abstractmethod
    def dimension(self) -> int:
        """Length of every produced vector."""

    @abstractmethod
    def embed(self, texts: Sequence[str], batch_size: int = 32) -> list[list[float]]:
        """Embed a batch of texts. Empty strings produce zero vectors."""

    def embed_one(self, text: str) -> list[float]:
        return self.embed([text])[0]


class HashingEmbedder(Embedder):
    """Deterministic feature-hashing n-gram embedder (pure stdlib, offline).

    Each token contributes itself plus 3-5 character n-grams (so inflections
    like "restaurants"/"restaurant" share features). Features are hashed into a
    fixed-size space with a stable keyed digest (never the per-process-randomized
    builtin ``hash()``), weighted with sublinear term frequency and
    L2-normalized. Identical input always yields identical vectors.
    """

    def __init__(self, dimensions: int = 512, stopwords: frozenset[str] = _STOPWORDS):
        if dimensions <= 0:
            raise ValueError("dimensions must be > 0")
        self._dimensions = int(dimensions)
        self._stopwords = stopwords

    @property
    def name(self) -> str:
        return f"hash-ngram-{self._dimensions}"

    @property
    def dimension(self) -> int:
        return self._dimensions

    def embed(self, texts: Sequence[str], batch_size: int = 32) -> list[list[float]]:
        del batch_size  # pure python; batching changes nothing
        return [self._embed_one(text) for text in texts]

    def _embed_one(self, text: str) -> list[float]:
        features = self._features(text)
        vector = [0.0] * self._dimensions
        counts: dict[int, tuple[int, int]] = {}
        for index, sign in features:
            count, _ = counts.get(index, (0, sign))
            counts[index] = (count + 1, sign)
        for index, (count, sign) in counts.items():
            vector[index] = (1.0 + math.log(count)) * sign
        return _l2_normalize(vector)

    def _features(self, text: str) -> list[tuple[int, int]]:
        """(index, sign) feature pairs for one document, memoized per call."""
        memo: dict[str, tuple[int, int]] = {}
        features: list[tuple[int, int]] = []
        for token in _TOKEN_RE.findall((text or "").lower()):
            if token in self._stopwords:
                continue
            for feature in _ngrams(token):
                entry = memo.get(feature)
                if entry is None:
                    entry = _stable_hash_feature(feature, self._dimensions)
                    memo[feature] = entry
                features.append(entry)
        return features


def _ngrams(token: str) -> list[str]:
    """The token itself plus 3-5 character n-grams (cheap morphology)."""
    grams = [token]
    if len(token) <= 5:
        return grams
    for size in (3, 4, 5):
        for start in range(0, len(token) - size + 1):
            grams.append(token[start : start + size])
    return grams


def _stable_hash_feature(feature: str, dimensions: int) -> tuple[int, int]:
    """Deterministic (index, sign) for a feature using a keyed digest."""
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=16).digest()
    index = int.from_bytes(digest[:8], "big") % dimensions
    sign = 1 if (digest[8] & 1) else -1
    return (index, sign)


def _l2_normalize(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0.0:
        return vector
    scale = 1.0 / norm
    return [value * scale for value in vector]


class SentenceTransformersEmbedder(Embedder):
    """Optional sentence-transformers embedder (best semantic quality).

    The library and model weights are loaded lazily from local storage only.
    Falls back to ``fallback_model`` when the primary model fails to load.
    """

    def __init__(
        self,
        model_name: str,
        *,
        device: str = "cpu",
        fallback_model: Optional[str] = None,
    ):
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
        except Exception as exc:  # pragma: no cover - optional dependency
            raise EmbeddingUnavailableError(
                "sentence-transformers is not installed. Install the optional "
                "'search' dependencies (requirements-search.txt) or use the "
                "default deterministic hash embedder."
            ) from exc

        self._model_name = model_name
        self._fallback_model = fallback_model
        self._model = self._load(model_name, device, SentenceTransformer)
        self._device = device

    def _load(self, model_name: str, device: str, sentence_transformer_cls) -> object:
        try:
            return sentence_transformer_cls(model_name, device=device, local_files_only=True,
                                            trust_remote_code=False)
        except Exception:
            if self._fallback_model and self._fallback_model != model_name:
                return sentence_transformer_cls(self._fallback_model, device=device, local_files_only=True,
                                                trust_remote_code=False)
            raise

    @property
    def name(self) -> str:
        loaded = getattr(self._model, "model_card_data", None)
        resolved = getattr(loaded, "model_name", None) or self._model_name
        return f"sentence:{resolved}"

    @property
    def dimension(self) -> int:
        return int(getattr(self._model, "get_sentence_embedding_dimension", lambda: 384)())

    def embed(self, texts: Sequence[str], batch_size: int = 32) -> list[list[float]]:
        vectors = self._model.encode(
            list(texts),
            batch_size=int(batch_size),
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        return [[float(value) for value in vector] for vector in vectors]


_FASTEMBED_MODEL_ALIASES: dict[str, str] = {
    "all-minilm-l6-v2": "sentence-transformers/all-MiniLM-L6-v2",
    "bge-small-en-v1.5": "BAAI/bge-small-en-v1.5",
}


def _resolve_fastembed_model(model_name: Optional[str]) -> str:
    raw = (model_name or "").strip()
    if not raw:
        return "BAAI/bge-small-en-v1.5"
    return _FASTEMBED_MODEL_ALIASES.get(raw.lower(), raw)


class FastEmbedder(Embedder):
    """Lightweight ONNX CPU embedder backed by ``fastembed`` (no PyTorch).

    When ``local_files_only=True`` (used by ``auto`` mode), only already-cached
    weights are loaded so offline environments and test suites never stall on
    unexpected network downloads.
    """

    def __init__(
        self,
        model_name: str = "BAAI/bge-small-en-v1.5",
        *,
        fallback_model: Optional[str] = "BAAI/bge-small-en-v1.5",
        local_files_only: bool = False,
        threads: Optional[int] = None,
    ):
        try:
            from fastembed import TextEmbedding  # type: ignore
        except Exception as exc:  # pragma: no cover - optional dependency
            raise EmbeddingUnavailableError(
                "fastembed is not installed. Install fastembed or use the "
                "default deterministic hash embedder."
            ) from exc

        primary = _resolve_fastembed_model(model_name)
        fallback = _resolve_fastembed_model(fallback_model) if fallback_model else None
        self._model_name = primary
        self._fallback_model = fallback
        self._model = self._load(
            primary,
            fallback,
            TextEmbedding,
            local_files_only=local_files_only,
            threads=threads,
        )
        self._dimension: Optional[int] = None

    def _load(
        self,
        primary: str,
        fallback: Optional[str],
        text_embedding_cls: Any,
        *,
        local_files_only: bool,
        threads: Optional[int],
    ) -> Any:
        kwargs: dict[str, Any] = {}
        if local_files_only:
            kwargs["local_files_only"] = True
        if threads is not None:
            kwargs["threads"] = int(threads)
        try:
            return text_embedding_cls(model_name=primary, **kwargs)
        except Exception as primary_exc:
            if fallback and fallback != primary:
                try:
                    self._model_name = fallback
                    return text_embedding_cls(model_name=fallback, **kwargs)
                except Exception as fallback_exc:
                    raise EmbeddingUnavailableError(
                        f"fastembed failed to load '{primary}' or fallback '{fallback}': {fallback_exc}"
                    ) from fallback_exc
            raise EmbeddingUnavailableError(
                f"fastembed failed to load '{primary}': {primary_exc}"
            ) from primary_exc

    @property
    def name(self) -> str:
        return f"fastembed:{self._model_name}"

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            size = getattr(self._model, "embedding_size", None)
            if isinstance(size, int) and size > 0:
                self._dimension = size
            else:
                sample = self.embed(["dimension probe"])
                self._dimension = len(sample[0]) if sample else 384
        return self._dimension

    def embed(self, texts: Sequence[str], batch_size: int = 32) -> list[list[float]]:
        if not texts:
            return []
        raw_vectors = self._model.embed(
            [str(text or "") for text in texts],
            batch_size=max(1, int(batch_size)),
        )
        vectors = [
            _l2_normalize([float(value) for value in vector])
            for vector in raw_vectors
        ]
        if vectors and self._dimension is None:
            self._dimension = len(vectors[0])
        return vectors


def get_embedder(config: SearchConfig) -> Embedder:
    """Factory: "hash" always works; "fastembed"/"sentence" use ONNX or torch.

    In "auto" mode: tries FastEmbedder using local cache first, then
    sentence-transformers if importable, and falls back to the deterministic
    hashing embedder when neither is available offline.
    """
    mode = (config.embedder or "auto").strip().lower()
    if mode == "hash":
        return HashingEmbedder(dimensions=config.hash_dimensions)
    if mode == "fastembed":
        return FastEmbedder(
            config.embedding_model,
            fallback_model=config.embedding_model_fallback,
        )
    if mode == "sentence":
        return SentenceTransformersEmbedder(
            config.embedding_model,
            device=config.embedding_device,
            fallback_model=config.embedding_model_fallback,
        )
    try:
        return FastEmbedder(
            config.embedding_model,
            fallback_model=config.embedding_model_fallback,
            local_files_only=True,
        )
    except EmbeddingUnavailableError:
        pass
    try:
        return SentenceTransformersEmbedder(
            config.embedding_model,
            device=config.embedding_device,
            fallback_model=config.embedding_model_fallback,
        )
    except EmbeddingUnavailableError:
        return HashingEmbedder(dimensions=config.hash_dimensions)
