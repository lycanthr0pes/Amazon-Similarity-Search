"""Source-owned retrieval and reference-image prompts; no LLM or inferred names."""

from dataclasses import dataclass, replace
import hashlib
import json
import re

from src.search_v2.bonsai_adapter import BonsaiCompactSearchIntentDraft, _explicit_source_price
from src.search_v2.bonsai_visual_conditions import validate_visual_conditions
from src.search_v2.counterfactual_image import VisualConditionSet
from src.search_v2.lexical_structure import syntax_remainder, validate_structure
from src.search_v2.intent import (
    NormalizedSearchIntent,
    build_intent_provenance,
    normalize_search_intent,
)
from src.search_v2.query_planner import SearchQueryPlan, build_search_query_plan
from src.search_v2.source_constraints import _Fact, _common_facts, _source_facts
from src.search_v2.tokenizer import _analyze_japanese_source, tokenize_search_text
from src.search_v2.typed_requirements import DEFAULT_ATTRIBUTE_REGISTRY
from src.search_v2.candidate_title import title_metadata
from src.search_v2.condition_language import (
    PROFILE as LANGUAGE_PROFILE,
    analyze_conditions,
    ConditionLanguageError,
)


@dataclass(frozen=True, repr=False)
class CandidateQueries:
    retrieval_intent: NormalizedSearchIntent
    query_plan: SearchQueryPlan
    facts: tuple[_Fact, ...]
    image_prompt: str
    price_strength: str = "required"
    price_quote: str | None = None
    price_start: int = 0


def _mask_clause(text, clause):
    end = clause.start + len(clause.quote)
    return text[: clause.start] + " " * len(clause.quote) + text[end:]


def build_candidate_queries(
    source: str,
    *,
    visual_conditions: VisualConditionSet | None = None,
    structure=None,
    language_profile=LANGUAGE_PROFILE,
) -> CandidateQueries:
    if type(source) is not str or not 0 < len(source) <= 2000:
        raise ValueError("Invalid candidate source")
    analyzed = _analyze_japanese_source(source)
    expressions = analyze_conditions(source, structure=structure) if language_profile else ()
    neutral = [e for e in expressions if e.strength == "neutral"]
    remaining_source = analyzed.text
    for expression in neutral:
        remaining_source = _mask_clause(remaining_source, expression)
    _, metadata_quotes = title_metadata(analyzed.text)
    for quote in metadata_quotes:
        remaining_source = remaining_source.replace(quote, " " * len(quote))
    if visual_conditions is not None:
        visual_conditions = validate_visual_conditions(
            source, visual_conditions, structure=structure, natural=bool(language_profile)
        )
        visual_clauses = sorted(visual_conditions.conditions, key=lambda c: c.source_start)
        for condition in visual_clauses:
            remaining_source = (
                remaining_source[: condition.source_start]
                + " " * (condition.source_end - condition.source_start)
                + remaining_source[condition.source_end :]
            )
    if structure is not None:
        validate_structure(source, structure)
        pieces, fact_positions = [], []
        for span in structure.fragments:
            original = span.text(remaining_source)
            quote = original.strip()
            start = span.start + len(original) - len(original.lstrip())
            if pieces:
                fact_positions.append(span.start)
            pieces.append(quote)
            fact_positions.extend(range(start, start + len(quote)))
        fact_source = "。".join(pieces)
    else:
        fact_source = remaining_source
    try:
        facts, uncertain = _source_facts(fact_source, natural=bool(language_profile))
    except ConditionLanguageError as error:
        if structure is None:
            raise
        raise ConditionLanguageError(
            [
                {
                    **issue,
                    "start": fact_positions[issue["start"]],
                    "end": fact_positions[issue["end"] - 1] + 1,
                }
                for issue in error.issues
            ]
        ) from None
    if structure is not None:
        # Joined, stripped fragments use local offsets; store normalized source offsets instead.
        facts = tuple(replace(f, start=fact_positions[f.start]) for f in facts)
    if visual_conditions is not None and not language_profile:
        # Common color/material facts retain their deterministic typed evidence;
        # the LLM proposal only owns the additional visual interpretation.
        common, ambiguous = _common_facts(analyzed, facts)
        facts = (*facts, *(f for f in common if f not in facts))
        uncertain |= ambiguous
    if visual_conditions is not None and language_profile:
        # Restore typed evidence only from the masked clauses, not from the product name.
        for condition in visual_clauses:
            common, _ = _source_facts(condition.source_phrase, natural=True)
            for fact in common:
                if fact.key != "custom" and fact not in facts:
                    facts += (replace(fact, start=condition.source_start + fact.start),)
    if uncertain:
        raise ValueError("Source relations require clarification before candidate retrieval")
    prices = [
        e for e in expressions if e.strength != "neutral" and re.search(r"[0-9].*円", e.target)
    ]
    price_strength = prices[0].strength if prices else "required"
    if len({p.strength for p in prices}) > 1:
        raise ConditionLanguageError(
            [{"start": p.start, "end": p.end, "code": "conflicting_conditions"} for p in prices]
        )
    remainder = remaining_source
    for clause in (*prices, *facts):
        remainder = (
            _mask_clause(remainder, clause)
            if language_profile
            else remainder.replace(clause.quote, " " * len(clause.quote))
        )
    if structure is not None:
        phrase = syntax_remainder(source, structure, masked=remainder)
    else:
        remainder = re.sub(r"[0-9]+(?:\.[0-9]+)?\s*(?:万|千)?円(?:以上|以下|以内)?", " ", remainder)
        segments = [s.strip() for s in re.split(r"[。\n、]", remainder) if s.strip()]
        # Do not absorb unparsed second conditions into a product name.
        if len(segments) != 1:
            raise ValueError("A product phrase and supported conditions are required")
        phrase = segments[0]
    tokens = tokenize_search_text(phrase, language="ja")
    if not tokens:
        raise ValueError("Candidate retrieval needs product terms")
    product = " ".join(tokens)
    if len(product) > 100:
        raise ValueError("Candidate product phrase exceeds the query limit")
    conditions, terms, visuals = [], [], []
    for fact in facts:
        if fact.key == "custom" and fact.label is None:
            continue
        condition = {
            "attribute_key": fact.key,
            "operator": fact.operator,
            "strength": fact.strength,
            "expected_value": fact.target,
        }
        if fact.key == "custom":
            condition["attribute_definition"] = fact.definition()
        conditions.append(condition)
        if fact.strength == "required":
            terms.append(fact.quote)
        if fact.strength != "excluded" and any(
            d.attribute_key == fact.key and d.visual_prompt_allowed
            for d in DEFAULT_ATTRIBUTE_REGISTRY.definitions
        ):
            visuals.append(fact.quote)
    draft = BonsaiCompactSearchIntentDraft.model_validate(
        {"product_name_ja": product, "required_terms_ja": terms, "typed_conditions": conditions}
    ).to_search_intent_draft()
    price_source = analyzed.text
    for expression in sorted(expressions, key=lambda e: e.start, reverse=True):
        replacement = " " if expression.strength == "neutral" else expression.target
        price_source = (
            price_source[: expression.start] + replacement + price_source[expression.end :]
        )
    price = _explicit_source_price(_analyze_japanese_source(price_source))
    if price is not None:
        draft.price = price
    response = json.dumps(draft.model_dump(mode="json"), ensure_ascii=False).encode()
    provenance = build_intent_provenance(
        source_input=source,
        prompt=b"sudachi-candidate-projection-v2:condition-language-v1"
        if language_profile
        else b"sudachi-candidate-projection-v1",
        schema=b"source-facts-v1",
        response=response,
    )
    intent = normalize_search_intent(source, draft, provenance=provenance)
    image = "白い背景に置かれた商品の参考写真。商品: " + product
    if visuals:
        image += "。外観条件: " + "、".join(visuals)
    if visual_conditions is not None:
        image += "。確認対象の視覚条件: " + "、".join(
            c.source_phrase for c in visual_conditions.conditions
        )
    image += "。文字や性能値を描かない。"
    return CandidateQueries(
        intent,
        build_search_query_plan(intent),
        facts,
        image,
        price_strength,
        prices[0].quote if prices else None,
        prices[0].start if prices else 0,
    )


def candidate_source_sha256(source: str) -> str:
    return hashlib.sha256(source.encode()).hexdigest()
