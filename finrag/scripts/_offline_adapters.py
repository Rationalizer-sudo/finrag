# -*- coding: utf-8 -*-
"""离线演示适配器（仅用于本机演示/验收，不改变生产链路）。

当本机没有 Docker / Milvus、或阿里云百炼的 embedding 免费额度耗尽时，
生产链路无法完整跑通。本模块提供两个与生产接口完全一致的本地实现：

* :class:`LocalHashEmbedder` —— 词袋哈希 + L2 归一化的确定性向量（1024 维），
  用于在没有 embedding API 的情况下把「解析 → 切分 → 向量化 → 写入」跑通；
* :class:`NumpyVectorStore` —— 内存向量库（余弦相似度、标量过滤、批量 upsert），
  接口对齐 :class:`app.db.milvus_store.MilvusVectorStore`。

**两者都只用于演示**：生产环境仍然严格使用 Milvus + 通义千问 embedding。
"""

from __future__ import annotations

import hashlib
import math
import re
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from app.core.logging_conf import get_logger
from app.db.milvus_store import ClauseVector, VectorHit
from app.retrieval.tokenizer import tokenize

logger = get_logger(__name__)


class LocalHashEmbedder:
    """确定性哈希向量器（维度与 ``QWEN_EMBEDDING_DIM`` 对齐）。"""

    def __init__(self, dim: int = 1024) -> None:
        self.dim = int(dim)

    @property
    def dimension(self) -> int:
        return self.dim

    def status(self) -> Dict[str, Any]:
        return {
            "provider": "local-hash-demo",
            "model": "local-hash-demo",
            "dimension": self.dim,
            "configured": True,
            "note": "离线演示向量器，非通义千问 embedding",
        }

    def _vector(self, text: str) -> List[float]:
        vector = np.zeros(self.dim, dtype=np.float32)
        for token in tokenize(text or ""):
            digest = hashlib.md5(token.encode("utf-8")).hexdigest()
            index = int(digest[:8], 16) % self.dim
            sign = 1.0 if int(digest[8:9], 16) % 2 == 0 else -1.0
            vector[index] += sign
        norm = float(np.linalg.norm(vector))
        if norm == 0.0:
            vector[0] = 1.0
            return vector.tolist()
        return (vector / norm).tolist()

    def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        return [self._vector(text) for text in texts]

    def embed_query(self, text: str) -> List[float]:
        return self._vector(text)


class NumpyVectorStore:
    """内存向量库（与 MilvusVectorStore 同接口，供离线演示使用）。"""

    def __init__(self, dim: int = 1024, metric_type: str = "COSINE") -> None:
        self.dim = int(dim)
        self.metric_type = metric_type
        self.collection = "finrag_clause_local_demo"
        self.rows: Dict[int, ClauseVector] = {}

    # ------------------------------------------------------------- 元信息
    @property
    def uri(self) -> str:
        return "memory://local-demo"

    def close(self) -> None:
        return None

    def ensure_collection(self, drop: bool = False) -> Dict[str, Any]:
        if drop:
            self.rows.clear()
        return self.describe()

    def describe(self) -> Dict[str, Any]:
        return {
            "collection": self.collection,
            "exists": True,
            "dim": self.dim,
            "index_type": "NUMPY_BRUTE_FORCE",
            "metric_type": self.metric_type,
            "fields": [
                {"name": "pk", "type": "INT64", "params": {}},
                {"name": "embedding", "type": "FLOAT_VECTOR", "params": {"dim": self.dim}},
            ],
        }

    def health(self) -> Dict[str, Any]:
        return {
            "connected": True,
            "backend": "memory",
            "uri": self.uri,
            "collection": self.collection,
            "dim": self.dim,
            "collection_exists": True,
            "vector_count": len(self.rows),
        }

    # ------------------------------------------------------------- 写入
    def upsert_clauses(self, rows: Sequence[ClauseVector], batch_size: int = 500) -> int:
        for row in rows:
            self.rows[int(row.pk)] = row
        return len(rows)

    def flush(self) -> None:
        return None

    def delete_by_pks(self, pks: Sequence[int]) -> int:
        removed = 0
        for pk in pks:
            if self.rows.pop(int(pk), None) is not None:
                removed += 1
        return removed

    def delete_by_document(self, document_id: int) -> int:
        targets = [pk for pk, row in self.rows.items() if int(row.document_id) == int(document_id)]
        return self.delete_by_pks(targets)

    # ------------------------------------------------------------- 过滤
    @staticmethod
    def _match(row: ClauseVector, expr: str) -> bool:
        if not expr:
            return True
        for condition in re.split(r"\s+and\s+", expr):
            condition = condition.strip()
            if condition and not NumpyVectorStore._eval(row, condition):
                return False
        return True

    @staticmethod
    def _eval(row: ClauseVector, condition: str) -> bool:
        text = condition.strip()
        while text.startswith("(") and text.endswith(")"):
            text = text[1:-1].strip()
        if " or " in text:
            return any(NumpyVectorStore._eval(row, part) for part in re.split(r"\s+or\s+", text))

        match = re.match(r"(\w+)\s+in\s+\[(.*)\]$", text)
        if match:
            field, raw = match.group(1), match.group(2)
            values = {v.strip().strip('"').strip("'") for v in raw.split(",") if v.strip()}
            return str(getattr(row, field, None)) in values

        match = re.match(r"(\w+)\s*(==|<=|>=|<|>)\s*(-?\d+)$", text)
        if match:
            field, operator, raw = match.group(1), match.group(2), int(match.group(3))
            actual = getattr(row, field, None)
            if actual is None:
                return False
            actual_int = int(actual)
            return {
                "==": actual_int == raw,
                "<=": actual_int <= raw,
                ">=": actual_int >= raw,
                "<": actual_int < raw,
                ">": actual_int > raw,
            }[operator]
        return True

    # ------------------------------------------------------------- 检索
    def search(
        self,
        vector: Sequence[float],
        top_k: int = 5,
        *,
        expr: str = "",
        output_fields: Optional[Sequence[str]] = None,
        ef_search: Optional[int] = None,
    ) -> List[VectorHit]:
        if not vector or not self.rows:
            return []
        candidates = [row for row in self.rows.values() if self._match(row, expr)]
        if not candidates:
            return []
        matrix = np.asarray([row.embedding for row in candidates], dtype=np.float32)
        query = np.asarray(vector, dtype=np.float32)
        norms = np.linalg.norm(matrix, axis=1) * (np.linalg.norm(query) or 1.0)
        norms[norms == 0] = 1.0
        scores = (matrix @ query) / norms
        order = np.argsort(-scores)[: int(top_k)]
        hits: List[VectorHit] = []
        for index in order:
            row = candidates[int(index)]
            hits.append(
                VectorHit(
                    pk=int(row.pk),
                    document_id=int(row.document_id),
                    score=float(scores[int(index)]),
                    fields={
                        "pk": int(row.pk),
                        "document_id": int(row.document_id),
                        "chunk_index": row.chunk_index,
                        "status": row.status,
                        "business_line": row.business_line,
                        "doc_type": row.doc_type,
                        "effective_ts": row.effective_ts,
                        "expiry_ts": row.expiry_ts,
                        "clause_no": row.clause_no,
                    },
                )
            )
        return hits

    def count(self, expr: str = "") -> int:
        return sum(1 for row in self.rows.values() if self._match(row, expr))


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """余弦相似度（调试用）。"""
    a = np.asarray(left, dtype=np.float32)
    b = np.asarray(right, dtype=np.float32)
    denominator = float(np.linalg.norm(a) * np.linalg.norm(b)) or 1.0
    return float(a @ b / denominator)


__all__ = ["LocalHashEmbedder", "NumpyVectorStore", "cosine"]
