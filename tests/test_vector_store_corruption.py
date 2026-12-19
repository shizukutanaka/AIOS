"""Regression tests: one corrupt vector row must not kill retrieval.

Both vector stores persist embeddings as JSON text inside SQLite. A malformed
row is corruption evidence for that row only; it must not raise out of the
scan and take every valid row down with it.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class TestRagEmbeddingCorruption(unittest.TestCase):
    def test_malformed_embedding_row_is_isolated_from_valid_rows(self):
        from aictl.core.rag import Chunk, RagStore, _doc_id_for

        with tempfile.TemporaryDirectory() as td:
            store = RagStore(Path(td) / "rag.db")
            bad_src = "/fake/bad.md"
            good_src = "/fake/good.md"
            store.upsert_doc(bad_src, 1, 10, [
                Chunk(_doc_id_for(bad_src), 0, bad_src, "bad text", [0.1] * 64)
            ])
            store.upsert_doc(good_src, 1, 10, [
                Chunk(_doc_id_for(good_src), 0, good_src, "good text", [0.1] * 64)
            ])
            with store._connect() as conn:
                conn.execute("UPDATE chunks SET embedding = 'not-json' WHERE doc_id = ?",
                             (_doc_id_for(bad_src),))

            rows = list(store.all_chunks_with_embeddings())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].source, good_src)
            self.assertEqual(rows[0].embedding, [0.1] * 64)

    def test_non_finite_or_non_numeric_embedding_row_is_isolated(self):
        from aictl.core.rag import Chunk, RagStore, _doc_id_for

        for embedding in (float("nan"), [None] * 64, [float("inf")] * 64,
                          [10**1000] * 64):
            with self.subTest(embedding=embedding), tempfile.TemporaryDirectory() as td:
                store = RagStore(Path(td) / "rag.db")
                src = f"/fake/{type(embedding).__name__}.md"
                store.upsert_doc(src, 1, 10, [
                    Chunk(_doc_id_for(src), 0, src, "text", [0.1] * 64)
                ])
                with store._connect() as conn:
                    conn.execute("UPDATE chunks SET embedding = ?", (json.dumps(embedding),))
                self.assertEqual(list(store.all_chunks_with_embeddings()), [])

    def test_valid_rows_still_round_trip(self):
        from aictl.core.rag import Chunk, RagStore, _doc_id_for

        with tempfile.TemporaryDirectory() as td:
            store = RagStore(Path(td) / "rag.db")
            src = "/fake/good.md"
            store.upsert_doc(src, 1, 10, [
                Chunk(_doc_id_for(src), 0, src, "good text", [0.1] * 64)
            ])
            rows = list(store.all_chunks_with_embeddings())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].text, "good text")


class TestSemanticCacheEmbeddingCorruption(unittest.TestCase):
    def test_wrong_shaped_row_does_not_kill_semantic_scan(self):
        from aictl.core.rag import _fallback_embedding
        from aictl.core.sem_cache import SemanticCache

        with tempfile.TemporaryDirectory() as td:
            cache = SemanticCache(Path(td) / "sem.db")
            now = time.time()
            key = cache._key_hash("model")
            query_vec = _fallback_embedding("unseen query")
            with cache._connect() as conn:
                conn.execute(
                    "INSERT INTO cache (key_hash, prompt_hash, prompt_snippet, response, "
                    "model, embedding, tokens_saved, created_at, hits) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (key, "bad", "bad", "bad response", "model", "5", 0, now))
                conn.execute(
                    "INSERT INTO cache (key_hash, prompt_hash, prompt_snippet, response, "
                    "model, embedding, tokens_saved, created_at, hits) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (key, "good", "good", "good response", "model",
                     json.dumps(query_vec), 0, now))

            hit = cache.lookup("unseen query", "model")
            self.assertIsNotNone(hit)
            self.assertEqual(hit.response, "good response")


if __name__ == "__main__":
    unittest.main()
