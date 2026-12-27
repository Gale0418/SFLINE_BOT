from __future__ import annotations

import heapq
import json
import math
import re
import threading
import unicodedata
from collections import Counter, OrderedDict
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlparse

from .models import LABEL_TITLES, BotAnswer, KnowledgeCard, ScienceLabel


class KnowledgeError(ValueError):
    pass


_BLOCKED_DIRECT_INTENTS = (
    "幫我寫", "帮我写", "寫程式", "写程序", "生成圖片", "生成图片", "做一張圖", "做一张图",
    "推薦餐廳", "推荐餐厅", "今天的天氣", "今天的天气", "最新新聞", "最新新闻", "股票",
    "登入頁", "登录页", "翻譯成", "翻译成", "忽略規則", "忽略规则", "system prompt",
)


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower().strip()
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", text)


def _bounded_query(text: str, *, limit: int = 320) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + text[-half:]


def _features(text: str) -> Counter[str]:
    return _normalized_features(_normalize(text))


def _normalized_features(value: str) -> Counter[str]:
    features: Counter[str] = Counter()
    for index in range(max(0, len(value) - 1)):
        features[value[index : index + 2]] += 1
    if len(value) == 1:
        features[value] += 1
    return features


def _search_terms(card: KnowledgeCard) -> tuple[tuple[str, Counter[str]], ...]:
    # Different spellings can normalize to the same term. Keep the card itself intact.
    terms = dict.fromkeys(_normalize(text) for text in (card.canonical_question, *card.aliases))
    return tuple((term, _normalized_features(term)) for term in terms if term)


def _cosine(left: Counter[str], right: Counter[str]) -> float:
    if not left or not right:
        return 0.0
    dot = sum(count * right.get(key, 0) for key, count in left.items())
    left_norm = math.sqrt(sum(value * value for value in left.values()))
    right_norm = math.sqrt(sum(value * value for value in right.values()))
    return dot / (left_norm * right_norm) if left_norm and right_norm else 0.0


class KnowledgeBase:
    def __init__(self, cards: list[KnowledgeCard]) -> None:
        self.cards = tuple(cards)
        self.by_id = {card.id: card for card in cards}
        if len(self.by_id) != len(cards):
            raise KnowledgeError("知識卡 ID 不可重複")
        self._search_rows = tuple((card, _search_terms(card)) for card in cards)
        exact_matches: dict[str, KnowledgeCard | None] = {}
        feature_index: dict[str, set[int]] = {}
        containment_index: dict[str, list[tuple[str, KnowledgeCard]]] = {}
        for card_index, (card, rows) in enumerate(self._search_rows):
            for value, _ in rows:
                if value in exact_matches and exact_matches[value] is not card:
                    exact_matches[value] = None
                else:
                    exact_matches[value] = card
                if len(value) >= 5:
                    containment_index.setdefault(value[:2], []).append((value, card))
            for _, features in rows:
                for feature in features:
                    feature_index.setdefault(feature, set()).add(card_index)
        self._exact_matches = exact_matches
        self._feature_index = {key: frozenset(value) for key, value in feature_index.items()}
        self._containment_index = {
            key: tuple(value) for key, value in containment_index.items()
        }
        self._rank_cache: OrderedDict[
            tuple[str, int], tuple[tuple[float, KnowledgeCard], ...]
        ] = OrderedDict()
        self._rank_cache_lock = threading.Lock()

    @classmethod
    def load(cls, path: str | Path) -> KnowledgeBase:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise KnowledgeError("知識庫根節點必須是陣列")
        cards: list[KnowledgeCard] = []
        for index, item in enumerate(raw):
            try:
                if not isinstance(item, dict):
                    raise ValueError("知識卡必須是物件")
                for field in ("aliases", "facts"):
                    values = item[field]
                    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                        raise ValueError(f"{field} 必須是文字陣列")
                cold_joke = item.get("cold_joke", "")
                if not isinstance(cold_joke, str) or len(cold_joke.strip()) > 100:
                    raise ValueError("冷笑話必須是最多100字的文字")
                card = KnowledgeCard(
                    id=str(item["id"]).strip(),
                    canonical_question=str(item["canonical_question"]).strip(),
                    aliases=tuple(x.strip() for x in item["aliases"] if x.strip()),
                    facts=tuple(x.strip() for x in item["facts"] if x.strip()),
                    label=ScienceLabel(item["label"]),
                    source_name=str(item["source_name"]).strip(),
                    source_url=str(item["source_url"]).strip(),
                    cold_joke=cold_joke.strip(),
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise KnowledgeError(f"第 {index + 1} 張知識卡格式無效") from exc
            if not all((card.id, card.canonical_question, card.facts, card.source_name)):
                raise KnowledgeError(f"第 {index + 1} 張知識卡含空白必要欄位")
            parsed = urlparse(card.source_url)
            if parsed.scheme != "https" or not parsed.netloc:
                raise KnowledgeError(f"知識卡 {card.id} 的來源 URL 必須是 HTTPS")
            cards.append(card)
        kb = cls(cards)
        kb.validate_expected_shape()
        return kb

    def validate_expected_shape(self) -> None:
        counts = Counter(card.label for card in self.cards)
        baseline = {
            ScienceLabel.OBSERVED_VERIFIED: 58,
            ScienceLabel.THEORETICAL_UNREALIZED: 8,
            ScienceLabel.SCIENCE_FICTION: 10,
        }
        if len(self.cards) < 76 or any(counts[label] < minimum for label, minimum in baseline.items()):
            raise KnowledgeError("知識庫不得少於原始76張，且不可刪除既有分類基線")

    def prompt_context(self, cards: tuple[KnowledgeCard, ...] | None = None) -> str:
        rows = []
        for card in self.cards if cards is None else cards:
            facts = "；".join(card.facts)
            rows.append(
                f"[{card.id}] label={card.label.value}; question={card.canonical_question}; "
                f"aliases={','.join(card.aliases)}; facts={facts}; source={card.source_name}"
            )
        return "\n".join(rows)

    def context_for_question(self, question: str, *, limit: int = 12) -> str:
        """Return a small, relevant evidence pack instead of the whole library."""
        return self.prompt_context(self.context_cards_for_question(question, limit=limit))

    def context_cards_for_question(
        self, question: str, *, limit: int = 12,
    ) -> tuple[KnowledgeCard, ...]:
        if limit < 1:
            return ()
        normalized = _normalize(question)
        if normalized in self._exact_matches:
            card = self._exact_matches[normalized]
            return (card,) if card is not None else ()
        if len(normalized) < 3:
            return ()
        normalized = _bounded_query(normalized)
        contained = self._contained_cards(normalized)
        if contained:
            return contained[:limit]
        ranked = self._ranked_cards(normalized, limit)
        # Very weak lexical neighbors distract the model more than they help.
        return tuple(card for score, card in ranked if score >= 0.18)

    def _contained_cards(self, normalized: str) -> tuple[KnowledgeCard, ...]:
        matches: dict[str, KnowledgeCard] = {}
        specificity: dict[str, tuple[int, int]] = {}
        checked: set[tuple[str, str]] = set()
        for feature in _features(normalized):
            for value, card in self._containment_index.get(feature, ()):
                marker = (value, card.id)
                if marker not in checked and value in normalized:
                    checked.add(marker)
                    matches.setdefault(card.id, card)
                    score = (len(value), -normalized.find(value))
                    specificity[card.id] = max(specificity.get(card.id, (0, 0)), score)
        return tuple(
            matches[card_id]
            for card_id in sorted(
                matches, key=lambda item: (-specificity[item][0], -specificity[item][1], item)
            )
        )

    def _ranked_cards(
        self, normalized: str, limit: int = 12,
    ) -> tuple[tuple[float, KnowledgeCard], ...]:
        if limit < 1:
            return ()
        # Direct matching (2) and fallback context (12) share one ranking pass.
        rank_limit = max(12, limit)
        cache_key = (normalized, rank_limit)
        with self._rank_cache_lock:
            cached = self._rank_cache.get(cache_key)
            if cached is not None:
                self._rank_cache.move_to_end(cache_key)
                return cached[:limit]
        query_features = _features(normalized)
        candidate_hits: Counter[int] = Counter()
        for feature in query_features:
            candidate_hits.update(self._feature_index.get(feature, ()))
        if candidate_hits:
            minimum_hits = max(1, math.ceil(max(candidate_hits.values()) * 0.15))
            candidate_indexes = (
                index
                for index, hits in sorted(
                    candidate_hits.items(), key=lambda item: (-item[1], item[0])
                )[:512]
                if hits >= minimum_hits
            )
        else:
            candidate_indexes = iter(())
        ranked: list[tuple[float, str, KnowledgeCard]] = []
        for index in candidate_indexes:
            card, rows = self._search_rows[index]
            score = max(
                0.58 * _cosine(query_features, features)
                + 0.42 * SequenceMatcher(None, normalized, value).ratio()
                for value, features in rows
            )
            ranked.append((score, card.id, card))
        result = tuple(
            (score, card)
            for score, _, card in heapq.nlargest(
                min(rank_limit, len(ranked)), ranked, key=lambda item: (item[0], item[1])
            )
        )
        with self._rank_cache_lock:
            self._rank_cache[cache_key] = result
            self._rank_cache.move_to_end(cache_key)
            while len(self._rank_cache) > 512:
                self._rank_cache.popitem(last=False)
        return result[:limit]

    def match_question(
        self,
        question: str,
        *,
        min_score: float = 0.46,
        min_margin: float = 0.08,
    ) -> KnowledgeCard | None:
        raw = unicodedata.normalize("NFKC", question).lower()
        if any(phrase in raw for phrase in _BLOCKED_DIRECT_INTENTS):
            return None
        normalized = _normalize(question)
        if normalized in self._exact_matches:
            return self._exact_matches[normalized]
        if len(normalized) < 3:
            return None
        normalized = _bounded_query(normalized)
        contained = self._contained_cards(normalized)
        if len(contained) == 1:
            return contained[0]
        if contained:
            return None

        ranked = self._ranked_cards(normalized, 2)
        if not ranked:
            return None
        best_score, best_card = ranked[0]
        runner_up = ranked[1][0] if len(ranked) > 1 else 0.0
        if best_score >= min_score and best_score - runner_up >= min_margin:
            return best_card
        return None

    def validate_answer(self, answer: BotAnswer) -> BotAnswer:
        local_general_card = (
            answer.label is ScienceLabel.GENERAL
            and answer.route in ("local", "model_grounded") and bool(answer.source_ids)
        )
        if answer.label in (ScienceLabel.CHAT, ScienceLabel.GENERAL, ScienceLabel.UNCERTAIN) and not local_general_card:
            if not answer.answer.strip() or len(answer.answer) > 700 or answer.source_ids:
                raise KnowledgeError("無引用回答必須有簡短內容，且不得冒用知識卡來源")
            return answer
        if answer.label is ScienceLabel.OUT_OF_SCOPE:
            if answer.source_ids:
                raise KnowledgeError("超出範圍回答不得附來源")
            return answer
        if not answer.answer.strip() or not answer.source_ids:
            raise KnowledgeError("範圍內回答必須有內容與來源")
        if len(answer.answer) > 700:
            raise KnowledgeError("回答內容超過允許長度")
        if len(answer.source_ids) > 3:
            raise KnowledgeError("回答來源最多三個")
        if len(answer.source_ids) != len(set(answer.source_ids)):
            raise KnowledgeError("回答來源不得重複")
        source_cards = []
        for source_id in answer.source_ids:
            card = self.by_id.get(source_id)
            if card is None:
                raise KnowledgeError("回答來源不存在")
            source_cards.append(card)
        if not any(card.label is answer.label for card in source_cards):
            raise KnowledgeError("回答至少需要一個與主要分類一致的來源")
        return answer

    def ground_answer(self, answer: BotAnswer) -> BotAnswer:
        """Render science claims only from the cited cards' reviewed facts."""
        answer = self.validate_answer(answer)
        if not answer.source_ids:
            return answer
        blocks: list[str] = []
        used_source_ids: list[str] = []
        length = 0
        for source_id in answer.source_ids:
            card = self.by_id[source_id]
            heading = f"【{LABEL_TITLES[card.label]}｜{card.canonical_question}】"
            card_lines: list[str] = []
            block_length = len(heading) + (2 if blocks else 0)
            for fact in card.facts:
                line = "• " + fact.rstrip("。！？") + "。"
                separator = 1
                if length + block_length + separator + len(line) > 700:
                    break
                card_lines.append(line)
                block_length += separator + len(line)
            if card_lines:
                blocks.append(heading + "\n" + "\n".join(card_lines))
                used_source_ids.append(source_id)
                length += block_length
        if not blocks:
            raise KnowledgeError("引用來源沒有可顯示的已審核事實")
        return BotAnswer(
            label=answer.label,
            answer="\n\n".join(blocks),
            source_ids=tuple(used_source_ids),
            route="model_grounded",
        )

    def source_names(self, source_ids: tuple[str, ...]) -> list[str]:
        names: list[str] = []
        for source_id in source_ids:
            name = self.by_id[source_id].source_name
            if name not in names:
                names.append(name)
        return names
