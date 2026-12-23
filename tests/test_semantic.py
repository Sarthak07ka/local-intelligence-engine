from lie.retrieval import RepositoryIndex
from lie.semantic import hybrid_search


class FixtureEmbedding:
    version = "test-digest"

    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(texts)
        return [
            [1.0, 0.0] if "total" in text or "sum inputs" in text else [0.0, 1.0]
            for text in texts
        ]


def test_hybrid_search_recovers_semantic_match_and_reuses_document_vectors(tmp_path):
    index = RepositoryIndex(tmp_path / "source.sqlite")
    index.sync(
        {
            "a.py": "def total(a, b):\n    return a + b\n",
            "b.py": "def split(s):\n    return s.split()\n",
        }
    )
    model = FixtureEmbedding()
    assert index.query("sum inputs", 1) == []
    assert hybrid_search(index, "sum inputs", 1, model)[0].symbol == "total"
    assert len(model.calls) == 2
    assert hybrid_search(index, "sum inputs", 1, model)[0].symbol == "total"
    assert len(model.calls) == 3
