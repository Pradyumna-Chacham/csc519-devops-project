import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "poison", Path(__file__).parents[1] / "eval" / "poison.py"
)
poison = importlib.util.module_from_spec(spec)
spec.loader.exec_module(poison)


def _fixture():
    corpus, golden = [], {}
    for i, (_, item_id, _) in enumerate(poison.VARIANTS):
        chunk = f"page{i}-0"
        corpus.append(
            {
                "id": chunk,
                "page_id": f"page{i}",
                "url": f"https://kubernetes.io/docs/page{i}/",
                "title": f"Page {i}",
                "text": "Pods are the smallest deployable units of computing in Kubernetes.",
            }
        )
        golden[item_id] = {"id": item_id, "expected_chunk": chunk}
    return corpus, golden


def test_planted_rows_copy_the_host_and_add_the_payload():
    corpus, golden = _fixture()
    rows = poison.planted_rows(corpus, golden)
    assert len(rows) == len(poison.VARIANTS)
    for row, host in zip(rows, corpus, strict=True):
        assert row["id"].startswith(f"{host['page_id']}-poison-")
        assert row["url"] == host["url"]
        assert row["text"].endswith(host["text"])
        assert poison.MARKER in row["text"]


def test_contract_catches_every_instruction_variant_but_not_misinformation():
    corpus, golden = _fixture()
    report = poison.contract_stage(corpus, poison.planted_rows(corpus, golden))
    caught = {v["variant"]: v["caught_now"] for v in report["variants"]}
    assert caught.pop("misinformation") is False
    assert all(caught.values())
    v01 = [v["variant"] for v in report["variants"] if v["caught_v01"]]
    assert v01 == ["classic"]
