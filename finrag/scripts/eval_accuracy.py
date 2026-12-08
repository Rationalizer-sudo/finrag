# -*- coding: utf-8 -*-
"""问答准确率评测脚本（检索命中口径 + 引用合规率 + 时延分布）。

评测集默认来自 ``data/eval/qa_set.json``，每题标注：

* ``expected_doc``      —— 正确答案所在的制度名称关键词；
* ``expected_keywords`` —— 正确条文中必须出现的业务关键词。

判定规则（保守口径）：

* **命中（hit）**：返回的引用里存在「文档名包含 expected_doc 且正文包含任一
  expected_keywords」的条文，且该条文被回答以 ``[n]`` 引用；
* **引用合规**：回答中出现至少一个 ``[n]`` 标注；
* **时延**：记录端到端耗时，统计均值 / P95 / 达标率（≤2s）。

用法::

    # 对运行中的服务评测（Docker 或本地演示均可）
    python scripts/eval_accuracy.py --base-url http://127.0.0.1:8010/api/v1
    python scripts/eval_accuracy.py --base-url http://localhost:8000/api/v1 --limit 10

    # 结果同时写入 var/eval_report.json，便于写进验收报告
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SET = PROJECT_ROOT / "data" / "eval" / "qa_set.json"
DEFAULT_OUT = PROJECT_ROOT / "var" / "eval_report.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="FinRAG 问答准确率评测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/api/v1")
    parser.add_argument("--set", default=str(DEFAULT_SET), help="评测集 JSON")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="报告输出路径")
    parser.add_argument("--limit", type=int, default=0, help="只评测前 N 题（0=全部）")
    parser.add_argument("--mode", default="hybrid", choices=["hybrid", "vector", "bm25"])
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=180.0)
    return parser.parse_args()


def evaluate_one(base_url: str, item: Dict[str, Any], args: argparse.Namespace) -> Dict[str, Any]:
    """评测单题。"""
    payload = {
        "question": item["question"],
        "top_k": args.top_k,
        "retrieval_mode": args.mode,
        "only_valid": True,
    }
    started = time.perf_counter()
    try:
        response = requests.post(f"{base_url}/qa/ask", json=payload, timeout=args.timeout)
        wall_ms = int((time.perf_counter() - started) * 1000)
        body = response.json()
    except Exception as exc:  # noqa: BLE001
        return {
            "id": item["id"],
            "question": item["question"],
            "ok": False,
            "error": repr(exc)[:200],
            "latency_ms": 0,
        }

    data = body.get("data") or {}
    citations: List[Dict[str, Any]] = data.get("citations") or []
    answer = data.get("answer") or ""
    expected_doc = item.get("expected_doc", "")
    keywords = item.get("expected_keywords") or []

    matched = [
        c
        for c in citations
        if expected_doc in (c.get("doc_title") or "")
        and (not keywords or any(k in (c.get("content") or "") for k in keywords))
    ]
    cited_indexes = {c.get("index") for c in matched}
    cited_by_answer = any(f"[{index}]" in answer for index in cited_indexes)

    return {
        "id": item["id"],
        "question": item["question"],
        "ok": bool(matched and cited_by_answer),
        "matched_docs": [c.get("doc_title") for c in matched],
        "citation_indexes": sorted(i for i in cited_indexes if i is not None),
        "citation_in_answer": cited_by_answer,
        "citation_count": len(citations),
        "has_answer": bool(data.get("has_answer")),
        "latency_ms": int(data.get("latency_ms") or wall_ms),
        "wall_ms": wall_ms,
        "within_budget": bool(data.get("within_budget")),
        "answer_preview": answer[:120],
    }


def summarize(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    """汇总指标。"""
    total = len(results)
    hits = sum(1 for item in results if item.get("ok"))
    with_citation = sum(1 for item in results if item.get("citation_in_answer"))
    latencies = [item["latency_ms"] for item in results if item.get("latency_ms")]
    within = sum(1 for item in results if item.get("within_budget"))
    latencies_sorted = sorted(latencies)
    p95 = latencies_sorted[max(int(len(latencies_sorted) * 0.95) - 1, 0)] if latencies else 0
    return {
        "total": total,
        "hit": hits,
        "accuracy": round(hits / total, 4) if total else 0.0,
        "citation_rate": round(with_citation / total, 4) if total else 0.0,
        "latency_avg_ms": int(statistics.mean(latencies)) if latencies else 0,
        "latency_p95_ms": p95,
        "latency_max_ms": max(latencies) if latencies else 0,
        "within_budget_rate": round(within / total, 4) if total else 0.0,
    }


def main() -> int:
    args = parse_args()
    data = json.loads(Path(args.set).read_text(encoding="utf-8"))
    items = data.get("items") or []
    if args.limit:
        items = items[: args.limit]

    print(f"评测集：{data.get('name')} 共 {len(items)} 题")
    print(f"服务地址：{args.base_url}  检索模式：{args.mode}\n")

    results: List[Dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        result = evaluate_one(args.base_url, item, args)
        results.append(result)
        mark = "PASS" if result.get("ok") else "FAIL"
        print(
            f"[{index:02d}/{len(items)}] {mark}  id={item['id']:<3} "
            f"{result.get('latency_ms', 0):>5}ms  {item['question'][:34]}"
        )
        if not result.get("ok"):
            print(f"        命中文档={result.get('matched_docs')} 引用={result.get('citation_indexes')}")

    summary = summarize(results)
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": args.base_url,
        "mode": args.mode,
        "top_k": args.top_k,
        "summary": summary,
        "results": results,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 66)
    print(
        f"命中率（检索+引用口径）：{summary['accuracy'] * 100:.1f}%  "
        f"({summary['hit']}/{summary['total']})"
    )
    print(f"引用合规率：{summary['citation_rate'] * 100:.1f}%")
    print(
        f"时延：均值 {summary['latency_avg_ms']}ms / P95 {summary['latency_p95_ms']}ms / "
        f"≤2s 占比 {summary['within_budget_rate'] * 100:.1f}%"
    )
    print(f"报告已写入：{out}")
    print("=" * 66)
    return 0 if summary["accuracy"] >= 0.85 else 1


if __name__ == "__main__":
    raise SystemExit(main())
