import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "build_golden", Path(__file__).parents[1] / "eval" / "build_golden.py"
)
build_golden = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_golden)


def bench_row(i: int, kind: str) -> dict:
    return {
        "id": f"q{i}",
        "question": f"question {i}?",
        "answer": f"answer {i}",
        "source_chunk": f"page{i}-0",
        "source_page": f"page{i}",
        "page_kind": kind,
    }


def test_all_keeps_every_row_and_adds_no_refusals(tmp_path):
    bench = tmp_path / "qa_test.jsonl"
    rows = [bench_row(i, "concept" if i % 2 else "task") for i in range(7)]
    bench.write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = tmp_path / "items.jsonl"

    build_golden.main(["--all", "--bench", str(bench), "--out", str(out)])

    items = [json.loads(x) for x in out.read_text().splitlines()]
    assert [x["id"] for x in items] == [r["id"] for r in rows]
    assert not any(x["expect_abstain"] for x in items)
    assert items[0]["source"] == "k8s-docs-rag-bench/qa_test (CC BY 4.0)"
    assert items[0]["expected_chunk"] == "page0-0" and items[0]["category"] == "bench_task"
