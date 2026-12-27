"""Synthetic local cards only. No messaging, embeddings or network access."""
from collections import Counter
from difflib import SequenceMatcher
import json
import random
from unittest.mock import patch

import pytest

from eternal_polaris import knowledge
from eternal_polaris.knowledge import KnowledgeBase, KnowledgeError
from eternal_polaris.models import KnowledgeCard, ScienceLabel


def fixtures():
    labels = ["observed_verified"] * 58 + ["theoretical_unrealized"] * 8 + ["science_fiction"] * 10
    return [
        dict(id=f"row{i}", canonical_question=f"Sample number {i}", aliases=[f"代號{i}", f"代號 {i}"],
             facts=["Sample"], label=label, source_name="Synthetic", source_url="https://example.test")
        for i, label in enumerate(labels)
    ]


@pytest.mark.parametrize("invalid", [None, 42, [], "row", {"aliases": "ABC"}, {"facts": "ABC"},
                                   {"facts": [None]}, {"aliases": [42]}])
def test_bad_row_shape_has_indexed_error(tmp_path, invalid):
    data = fixtures()
    data[11] = {**data[11], **invalid} if isinstance(invalid, dict) else invalid
    file = tmp_path / "cards.json"
    file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(KnowledgeError, match="第 12 張"):
        KnowledgeBase.load(file)


def test_import_normalizes_each_term_once_and_preserves_card_aliases(tmp_path):
    file = tmp_path / "cards.json"
    data = fixtures()
    file.write_text(json.dumps(data), encoding="utf-8")
    with patch.object(knowledge, "_normalize", wraps=knowledge._normalize) as normalize:
        db = KnowledgeBase.load(file)
        assert normalize.call_count == sum(1 + len(row["aliases"]) for row in data)
    for row in data:
        card = db.by_id[row["id"]]
        assert card.aliases == tuple(row["aliases"])
        assert db.match_question(card.canonical_question.upper()) is card
        assert db.match_question(row["aliases"][0]) is card


def test_duplicate_normalized_aliases_keep_conflicts_and_rankings():
    rng = random.Random(13509)
    cards = [
        KnowledgeCard(f"id{i:02}", f"blue {i}", ("ＢＬＵＥ " + str(i), "blue-00", "blue00"),
                      ("Sample",), ScienceLabel.OBSERVED_VERIFIED, "fixture", "https://example.test")
        for i in range(16)
    ]
    db = KnowledgeBase(cards)
    assert db.match_question("blue 00") is None
    assert db.context_cards_for_question("BLUE-00") == ()
    for _ in range(32):
        query = "blue" + str(rng.randrange(100, 999))
        # Every synthetic card has the prefix, so all pass the lexical prefilter.
        def grams(value):
            return Counter(value[i:i+2] for i in range(len(value)-1))

        def score(card):
            values = [knowledge._normalize(v) for v in (card.canonical_question, *card.aliases)]
            return max(0.58 * knowledge._cosine(grams(query), grams(value))
                       + 0.42 * SequenceMatcher(None, query, value).ratio() for value in values)
        expected = sorted(((score(card), card.id) for card in cards), reverse=True)
        assert [(score, card.id) for score, card in db._ranked_cards(query, 16)] == expected


def test_importing_local_cards_does_not_require_service_sdks():
    from pathlib import Path
    import subprocess
    import sys

    code = """
import sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
sys.modules['linebot'] = sys.modules['openai'] = None
from eternal_polaris.knowledge import KnowledgeBase
assert 'eternal_polaris.app' not in sys.modules
sentinel = object()
sys.modules['eternal_polaris.app'] = SimpleNamespace(create_app=sentinel)
from eternal_polaris import create_app
assert create_app is sentinel
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", code, str(Path(__file__).parents[1] / "src")],
                   check=True, timeout=15)
