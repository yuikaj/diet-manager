"""Phase 6: Semantic recipe search via sentence-transformers + ChromaDB."""
from __future__ import annotations

import json
import logging
import os
import threading
from typing import Optional

_log = logging.getLogger(__name__)

_MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
_CHROMA_DIR = os.path.join(os.path.dirname(__file__), "..", "data", "chroma")
_COLLECTION  = "recipes"

# Lazy singletons
_embedder = None
_client   = None
_col      = None

# Model construction must be serialized — see _restore_register_parameter().
_embedder_lock = threading.Lock()


def _restore_register_parameter() -> None:
    """Undo a leaked `nn.Module.register_parameter` monkeypatch.

    `transformers.from_pretrained` builds the model on the meta device inside
    `init_on_device()`, which patches `nn.Module.register_parameter` **globally**
    (not per-thread) and restores it in a `finally`. Two overlapping loads
    interleave as A-patch → B-patch (saving A's patch as "original") → A-restore
    → B-restore, which leaves the meta-device patch installed permanently. Every
    model built afterwards then has parameters stuck on meta, and the first
    `.to(device)` dies with `NotImplementedError: Cannot copy out of meta tensor`.

    Streamlit runs each session/rerun in its own thread, so two clicks within the
    model's multi-second load window are enough to poison a long-lived server for
    good. The lock below prevents that; this walks the closure chain to recover a
    process that is already poisoned (otherwise only a restart fixes it).
    """
    import torch.nn as nn

    fn = nn.Module.register_parameter
    for _ in range(10):                       # bounded: patches nest at most a few deep
        if getattr(fn, "__qualname__", "") == "Module.register_parameter":
            nn.Module.register_parameter = fn
            return
        inner = None
        for cell in getattr(fn, "__closure__", None) or ():
            try:
                val = cell.cell_contents
            except ValueError:                # empty cell
                continue
            if callable(val) and getattr(val, "__name__", "") == "register_parameter":
                inner = val
                break
        if inner is None:
            return                            # unrecognized shape — leave it alone
        fn = inner


def _get_embedder():
    global _embedder
    if _embedder is not None:
        return _embedder
    with _embedder_lock:
        if _embedder is None:
            from sentence_transformers import SentenceTransformer
            _restore_register_parameter()
            import torch.nn as nn
            saved = nn.Module.register_parameter
            try:
                # device="cpu" 是刻意的：sentence-transformers 默认挑 mps，而这个
                # 模型很小、每次保存只编码一句话，GPU 的单次调用开销压过了收益。
                # 实测 mps 构造 9.30s / 单条 encode 0.900s，cpu 3.94s / 0.013s。
                _embedder = SentenceTransformer(_MODEL_NAME, device="cpu")
            finally:
                nn.Module.register_parameter = saved
    return _embedder


def _get_collection():
    global _client, _col
    if _col is None:
        import chromadb
        _client = chromadb.PersistentClient(path=_CHROMA_DIR)
        _col    = _client.get_or_create_collection(
            name=_COLLECTION,
            metadata={"hnsw:space": "cosine"},
        )
    return _col


def _recipe_text(recipe: dict, ingredients: list[dict]) -> str:
    """Build a single text string to embed for a recipe."""
    parts = [recipe.get("name", "")]
    cats  = recipe.get("category") or []
    if isinstance(cats, list):
        parts.extend(cats)
    methods = recipe.get("cooking_method") or []
    if isinstance(methods, list):
        parts.extend(methods)
    tags = recipe.get("tags") or []
    if isinstance(tags, list):
        parts.extend(tags)
    for ing in ingredients:
        parts.append(ing.get("name", ""))
    notes = recipe.get("notes") or ""
    if notes:
        parts.append(notes)
    steps = recipe.get("steps") or []
    if isinstance(steps, list) and steps:
        # Include first step only for brevity
        parts.append(str(steps[0]))
    return " ".join(p for p in parts if p)


def index_recipe(recipe: dict, ingredients: list[dict]) -> None:
    """Upsert a single recipe into the ChromaDB collection."""
    col  = _get_collection()
    emb  = _get_embedder()
    rid  = recipe["id"]
    text = _recipe_text(recipe, ingredients)
    vec  = emb.encode(text, normalize_embeddings=True).tolist()
    col.upsert(
        ids=[rid],
        embeddings=[vec],
        documents=[text],
        metadatas=[{"name": recipe.get("name", "")}],
    )


def index_all_recipes() -> int:
    """Index every recipe in the DB. Returns number indexed."""
    from db.recipes import get_all_recipes, get_ingredients
    recipes = get_all_recipes()
    col     = _get_collection()
    emb     = _get_embedder()
    if not recipes:
        return 0
    ids, vecs, docs, metas = [], [], [], []
    for r in recipes:
        ings = get_ingredients(r["id"])
        text = _recipe_text(r, ings)
        vec  = emb.encode(text, normalize_embeddings=True).tolist()
        ids.append(r["id"])
        vecs.append(vec)
        docs.append(text)
        metas.append({"name": r.get("name", "")})
    col.upsert(ids=ids, embeddings=vecs, documents=docs, metadatas=metas)
    return len(ids)


def semantic_search(query: str, top_k: int = 5) -> list[dict]:
    """Return up to top_k recipe dicts ranked by semantic similarity.

    Each result: {"id": ..., "name": ..., "score": float (0–1)}
    """
    col = _get_collection()
    if col.count() == 0:
        return []
    emb  = _get_embedder()
    vec  = emb.encode(query, normalize_embeddings=True).tolist()
    res  = col.query(query_embeddings=[vec], n_results=min(top_k, col.count()))
    out  = []
    ids_list   = res["ids"][0]
    metas_list = res["metadatas"][0]
    dists_list = res["distances"][0]
    for rid, meta, dist in zip(ids_list, metas_list, dists_list):
        out.append({
            "id":    rid,
            "name":  meta.get("name", ""),
            "score": round(1.0 - dist, 3),  # cosine similarity
        })
    return out


def get_indexed_count() -> int:
    try:
        return _get_collection().count()
    except Exception:
        # Wide on purpose: chromadb/embedder failures are not enumerable, and 0
        # is the useful answer — the UI then offers 「初始化语义索引」, whose
        # index_all_recipes() is unguarded and shows the real error. Logged so
        # the cause is in streamlit.err.log before anyone clicks.
        _log.exception("读取语义索引数量失败")
        return 0


def delete_recipe(recipe_id: str) -> None:
    # Raises on failure: the only caller (views/recipes.py delete button) reports
    # it. Swallowing here left a dead hit in 语义搜索 with no trace anywhere.
    _get_collection().delete(ids=[recipe_id])
