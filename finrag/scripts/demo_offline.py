# -*- coding: utf-8 -*-
"""本机离线演示入口（无 Docker / 无 Milvus / 无 embedding 额度时使用）。

它会用 **真实的应用代码**（FastAPI + 入库流水线 + 混合检索 + LangChain 生成链
+ 溯源/可信度）启动服务，只把两个外部依赖替换为本地实现：

* 向量库：内存 Numpy 向量库（代替 Milvus）；
* embedding：确定性哈希向量（代替通义千问 text-embedding）；
* 结构化存储：SQLite 文件（代替 MySQL）；
* LLM：**仍然是真实的通义千问兼容接口**（.env 中的 DASHSCOPE_API_KEY）。

用途：答辩演示、无容器环境下的功能自证。生产部署请使用 docker compose。

用法::

    python scripts/demo_offline.py                 # 默认 127.0.0.1:8010，首次自动入库 data/demo
    python scripts/demo_offline.py --reset         # 清空演示库重新入库
    python scripts/demo_offline.py --port 8020 --no-ingest
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
BACKEND_DIR = PROJECT_ROOT / "backend"

for path in (str(PROJECT_ROOT), str(BACKEND_DIR), str(SCRIPT_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

DEMO_DB = PROJECT_ROOT / "var" / "demo_offline.db"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="FinRAG 本机离线演示")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--data-dir", default=str(PROJECT_ROOT / "data" / "demo"))
    parser.add_argument("--no-ingest", action="store_true", help="跳过自动入库")
    parser.add_argument("--reset", action="store_true", help="删除演示库后重新建库入库")
    parser.add_argument("--no-llm", action="store_true", help="不调用真实 LLM（仅调试检索）")
    return parser.parse_args()


def prepare_env(args: argparse.Namespace) -> None:
    """在导入 app.* 之前固定演示环境变量。"""
    os.environ.setdefault("APP_ENV", "dev")
    os.environ.setdefault("APP_DEBUG", "false")
    if not os.environ.get("DATABASE_URL_OVERRIDE"):
        os.environ["DATABASE_URL_OVERRIDE"] = f"sqlite:///{DEMO_DB.as_posix()}"
    os.environ.setdefault("RETRIEVE_MODE", "hybrid")
    os.environ.setdefault("UPLOAD_DIR", str(PROJECT_ROOT / "var" / "uploads"))
    # 演示库是 SQLite，BM25 需要能读到全部条文；候选集适当放大
    os.environ.setdefault("RETRIEVE_CANDIDATE_K", "30")
    if args.reset and DEMO_DB.exists():
        DEMO_DB.unlink()
        print(f"[demo] 已删除旧演示库：{DEMO_DB}")


def ingest_demo_corpus(container, data_dir: Path) -> None:
    """把 data/demo 下的文本全部入库（已存在则跳过）。"""
    from sqlalchemy import text

    from app.db.session import get_session_factory

    files = sorted(data_dir.glob("*.txt"))
    if not files:
        print(f"[demo] 未找到语料：{data_dir}")
        return

    db = get_session_factory()()
    try:
        existing = db.execute(text("select count(*) from kb_document")).scalar() or 0
        if existing:
            print(f"[demo] 演示库已有 {existing} 篇文档，跳过入库（--reset 可重建）")
            return
        print(f"[demo] 开始入库 {len(files)} 篇演示制度文本 ...")
        started = time.perf_counter()
        ok = skipped = failed = 0
        for index, file_path in enumerate(files, start=1):
            result = container.ingest_pipeline.ingest_file(db, file_path, replace=True)
            if result.ok:
                ok += 1
            elif result.status == "skipped":
                skipped += 1
            else:
                failed += 1
                print(f"[demo] 入库失败 {file_path.name}: {result.message}")
            if index % 10 == 0:
                print(f"[demo] 进度 {index}/{len(files)}")
        elapsed = time.perf_counter() - started
        print(
            f"[demo] 入库完成：成功 {ok}，跳过 {skipped}，失败 {failed}，耗时 {elapsed:.1f}s"
        )
    finally:
        db.close()


def reindex_existing_chunks(container) -> None:
    """启动时把库里已有条文的向量补进内存向量库（内存库重启即失）。

    演示用的哈希向量化是纯本地计算，重建 1451 条只需数秒，因此每次启动都按
    MySQL/SQLite 中的条文重建一次，保证「向量检索」链路在重启后依然可用。
    """
    from app.db.milvus_store import ClauseVector
    from app.db.models import KnowledgeChunk
    from app.db.session import get_session_factory

    if getattr(container.vector_store, "rows", None):
        return
    db = get_session_factory()()
    try:
        chunks = db.query(KnowledgeChunk).order_by(KnowledgeChunk.id).all()
        if not chunks:
            return
        print(f"[demo] 正在为 {len(chunks)} 条既有条文重建内存向量 ...")
        started = time.perf_counter()
        vectors = container.embedder.embed_documents([c.content or "" for c in chunks])
        rows = [
            ClauseVector(
                pk=int(c.id),
                document_id=int(c.document_id),
                embedding=vector,
                chunk_index=int(c.chunk_index or 0),
                status=c.status or "状态待核",
                business_line=c.business_line or "",
                doc_type=c.doc_type or "",
                effective_ts=int(c.effective_ts or 0),
                expiry_ts=int(c.expiry_ts or 0),
                clause_no=c.clause_no or "",
            )
            for c, vector in zip(chunks, vectors)
        ]
        container.vector_store.upsert_clauses(rows)
        print(f"[demo] 向量重建完成：{len(rows)} 条，耗时 {time.perf_counter() - started:.1f}s")
    finally:
        db.close()


def main() -> int:
    args = parse_args()
    prepare_env(args)

    from app.core.config import get_settings
    from app.db.session import init_db
    from app.llm.qwen import QwenChatClient
    from app.services.container import build_container, set_container

    settings = get_settings()
    if args.no_llm:
        settings.dashscope_api_key = ""
    if not settings.dashscope_api_key:
        print(
            "[demo] 未配置 DASHSCOPE_API_KEY：问答会返回 502，但检索/知识库接口仍可用。\n"
            "       请在项目根目录 .env 中填写 DASHSCOPE_API_KEY 后重试。"
        )

    init_db()

    from _offline_adapters import LocalHashEmbedder, NumpyVectorStore

    container = build_container(
        settings,
        vector_store=NumpyVectorStore(dim=settings.qwen_embedding_dim),
        embedder=LocalHashEmbedder(dim=settings.qwen_embedding_dim),
        chat_client=QwenChatClient(settings),
    )
    set_container(container)

    if not args.no_ingest:
        ingest_demo_corpus(container, Path(args.data_dir))
    reindex_existing_chunks(container)

    from sqlalchemy import text

    from app.db.session import get_session_factory

    db = get_session_factory()()
    try:
        documents = db.execute(text("select count(*) from kb_document")).scalar() or 0
        chunks = db.execute(text("select count(*) from kb_chunk")).scalar() or 0
    finally:
        db.close()

    from app.main import create_app

    app = create_app(settings)
    print("=" * 68)
    print("FinRAG 离线演示已就绪")
    print(f"  文档数：{documents}    知识点（条文）数：{chunks}    向量数：{len(container.vector_store.rows)}")
    print(f"  对话模型：{settings.qwen_chat_model}    向量：local-hash-demo({settings.qwen_embedding_dim}d)")
    print(f"  Web 控制台：http://{args.host}:{args.port}/ui/")
    print(f"  接口文档：  http://{args.host}:{args.port}/docs")
    print("=" * 68)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
