"""LLM-driven websearch query expansion.

Kept out of ``websearch_core.py`` so that module stays LLM-agnostic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from textwrap import shorten

from loguru import logger

from chunkhound.llm_manager import LLMManager
from chunkhound.services import prompts

_WEB_EXPANSION_TOKENS = 800
_NUM_WEB_QUERIES = 3

# A minus inside a term isn't an exclusion operator.
_EXCLUSION = r"(?<![^\s(\[{])-(?:[\w-]+:)?"
_QUOTE_RE = re.compile(rf'({_EXCLUSION})?"')
_BARE_EXCLUSION_RE = re.compile(rf'{_EXCLUSION}(\w[^\s"()\[\]{{}}]*)')
_WORD_RE = re.compile(r"\w")
# Clearing a quote must not turn adjoining hyphens into an exclusion.
_LOOSE_QUOTE_RE = re.compile(r'"-*')


@dataclass(frozen=True)
class _Phrase:
    start: int
    end: int
    operator: str
    text: str


def _quoted_phrases(text: str) -> list[_Phrase]:
    phrases: list[_Phrase] = []
    quotes = list(_QUOTE_RE.finditer(text))
    opener: re.Match[str] | None = None
    for index, quote in enumerate(quotes):
        end = quote.end()
        before = text[end - 2] if end > 1 else ""
        after = text[end : end + 1]
        opener_only = bool(after and not after.isspace()) and (
            not before or before.isspace() or before in "([{" or bool(quote[1])
        )
        closer_only = bool(before and not before.isspace()) and (
            not after or after.isspace()
        )
        if opener is None:
            if not closer_only and not before.isdigit():
                opener = quote
        elif opener_only and index + 1 < len(quotes):
            # A new opener supersedes a loose one if it can still form a pair.
            opener = quote
        else:
            content = text[opener.end() : end - 1].strip()
            if content:
                phrases.append(_Phrase(opener.start(), end, opener[1] or "", content))
            opener = None
    return phrases


def _question_phrases(query: str) -> list[_Phrase]:
    phrases = _quoted_phrases(query)
    required = {p.text.casefold() for p in phrases if not p.operator}
    unique: dict[tuple[str, str], _Phrase] = {}
    for phrase in phrases:
        if not phrase.operator or phrase.text.casefold() not in required:
            unique.setdefault((phrase.operator, phrase.text), phrase)
    return list(unique.values())


def _whole_words(text: str) -> re.Pattern[str]:
    words = r"\s+".join(re.escape(word) for word in text.split())
    return re.compile(rf"(?<!\w){words}(?!\w)", re.IGNORECASE)


def _remove_terms(text: str, forbidden: list[re.Pattern[str]]) -> str:
    spans = [match.span() for pattern in forbidden for match in pattern.finditer(text)]
    if not spans:
        return text

    def replace(token: re.Match[str]) -> str:
        # Drop whole tokens so removing Redux from Redux-saga can't create -saga.
        start, end = token.span()
        return " " if any(start < hi and lo < end for lo, hi in spans) else token[0]

    return re.sub(r"\S+", replace, text)


def _contradicts_required(term: str, required: list[str], excluded: set[str]) -> bool:
    if term.casefold() in excluded:
        return False
    pattern = _whole_words(term)
    return any(pattern.search(phrase) for phrase in required)


def _clean_unquoted(
    text: str,
    forbidden: list[re.Pattern[str]],
    required: list[str],
    excluded: set[str],
) -> str:
    parts: list[str] = []
    cursor = 0
    for match in _BARE_EXCLUSION_RE.finditer(text):
        parts.append(_remove_terms(text[cursor : match.start()], forbidden))
        contradicts = _contradicts_required(match[1], required, excluded)
        parts.append(" " if contradicts else match[0])
        cursor = match.end()
    parts.append(_remove_terms(text[cursor:], forbidden))
    return "".join(parts)


def _short_excerpt(query: str, exclusions: list[re.Pattern[str]]) -> str:
    parts: list[str] = []
    cursor = 0
    for phrase in _quoted_phrases(query):
        parts.append(query[cursor : phrase.start])
        cursor = phrase.end
    parts.append(query[cursor:])
    text = _LOOSE_QUOTE_RE.sub(" ", '"'.join(parts))
    words = _remove_terms(text, exclusions).split()[:12]
    return shorten(" ".join(words), width=100, placeholder="")


def _collapse_edited_gap(cleaned: str, original: str) -> str:
    cleaned = _LOOSE_QUOTE_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned) if cleaned != original else original


def _repair_quotes(variant: str, query: str, user_phrases: list[_Phrase]) -> str:
    required = [p.text for p in user_phrases if not p.operator]
    excluded = {p.text for p in user_phrases if p.operator}
    excluded_folded = {text.casefold() for text in excluded}
    exclusions = [_whole_words(text) for text in excluded]
    # Don't remove a required phrase just because it contains an excluded term.
    forbidden = [p for p in exclusions if not any(p.search(text) for text in required)]
    kept: list[_Phrase] = []
    parts: list[str] = []
    gap: list[str] = []
    gap_start = cursor = 0
    for phrase in _quoted_phrases(variant):
        gap.append(
            _clean_unquoted(
                variant[cursor : phrase.start], forbidden, required, excluded_folded
            )
        )
        cursor = phrase.end
        if phrase.operator:
            contradicts = _contradicts_required(phrase.text, required, excluded_folded)
        else:
            contradicts = phrase.text.casefold() in excluded_folded or any(
                pattern.search(phrase.text) for pattern in forbidden
            )
        if contradicts:
            gap.append('"')
        else:
            original_gap = variant[gap_start : phrase.start]
            parts.append(_collapse_edited_gap("".join(gap), original_gap))
            parts.append(variant[phrase.start : phrase.end])
            gap_start = cursor
            gap.clear()
            kept.append(phrase)
    gap.append(_clean_unquoted(variant[cursor:], forbidden, required, excluded_folded))
    parts.append(_collapse_edited_gap("".join(gap), variant[gap_start:]))
    variant = "".join(parts).strip()

    positives = [p.text for p in kept if not p.operator]
    negatives = {p.text for p in kept if p.operator}
    if not any(_WORD_RE.search(text) for text in positives) and not any(
        _WORD_RE.search(_BARE_EXCLUSION_RE.sub(" ", part)) for part in parts[::2]
    ):
        variant = f"{_short_excerpt(query, exclusions)} {variant}".strip()

    # Check the cleaned model query, not additions, so overlaps don't hide a phrase.
    parts = [variant] if variant else []
    for phrase in user_phrases:
        if phrase.operator:
            present = phrase.text in negatives
        else:
            present = any(phrase.text in text for text in positives)
        if not present:
            parts.append(f'{phrase.operator}"{phrase.text}"')
    return " ".join(parts)


def _distinct_queries(queries: list[str], current_year: int) -> list[str]:
    occupied = set(queries)
    seen: set[str] = set()
    distinct: list[str] = []
    for query in queries:
        if query in seen:
            # With three slots, at most one suffix is taken when a duplicate appears.
            query = next(
                query + suffix
                for suffix in (f" {current_year}", " best practices")
                if query + suffix not in occupied
            )
            occupied.add(query)
        seen.add(query)
        distinct.append(query)
    return distinct


# JSON schema example values in the "Return JSON of the form:" line, not
# structural delimiters — excluded from the strip list.
_PLACEHOLDER_TAGS = frozenset({"<query1>", "<query2>", "<query3>"})

# Every `<name>` literal in the templates, stripped from user input so a
# crafted query can't terminate a delimiter and impersonate a new section.
# Regex requires the full `<name>` shape so `std::vector<int>` survives.
_PROMPT_TAG_LITERALS: tuple[str, ...] = tuple(
    sorted(
        set(
            re.findall(
                r"</?[A-Za-z_][A-Za-z0-9_]*>",
                prompts.WEBSEARCH_EXPANSION_USER
                + prompts.WEBSEARCH_EXPANSION_INSTRUCTIONS_BASELINE
                + prompts.WEBSEARCH_EXPANSION_INSTRUCTIONS_FOLLOWUP
                + prompts.WEBSEARCH_EXPANSION_FOLLOWUP_EXAMPLES,
            )
        )
        - _PLACEHOLDER_TAGS,
        key=len,
        reverse=True,
    )
)


def _strip_prompt_tags(s: str) -> str:
    # Fixpoint loop: `str.replace` is single-pass and does not rescan its
    # output, so a composed input like `<qu<query>ery>` would otherwise
    # collapse into a fresh `<query>` that survives the sanitizer.
    stripped: set[str] = set()
    while True:
        new = s
        for literal in _PROMPT_TAG_LITERALS:
            after = new.replace(literal, "")
            if after != new:
                stripped.add(literal)
                new = after
        if new == s:
            if stripped:
                logger.debug(
                    "Websearch expansion stripped prompt tag literals from user "
                    f"input: {sorted(stripped)}"
                )
            return s
        s = new


def _build_context_lines(query: str, previous_query: str | None) -> str:
    # Tag delimiters (not quotes) so inputs containing double quotes don't
    # produce malformed `""..."" ` sequences the LLM has to disambiguate.
    # Strip tag-name literals from the body so user text can't terminate
    # the delimiter and inject fake structure.
    query = _strip_prompt_tags(query)
    if previous_query:
        previous_query = _strip_prompt_tags(previous_query)
        return (
            f"<query>{query}</query>\n"
            f"<previous_query>{previous_query}</previous_query>"
        )
    return f"<query>{query}</query>"


def _build_instructions_block(previous_query: str | None) -> str:
    if previous_query:
        return prompts.WEBSEARCH_EXPANSION_INSTRUCTIONS_FOLLOWUP
    return prompts.WEBSEARCH_EXPANSION_INSTRUCTIONS_BASELINE


def _build_follow_up_examples(current_year: int, previous_query: str | None) -> str:
    if not previous_query:
        return ""
    return prompts.WEBSEARCH_EXPANSION_FOLLOWUP_EXAMPLES.format(
        current_year=current_year
    )


async def expand_web_queries(
    query: str,
    llm_manager: LLMManager | None,
    previous_query: str | None = None,
) -> list[str]:
    """Generate exactly 3 DuckDuckGo-optimized queries from the raw input.

    Contract:
    - Success: exactly 3 distinct queries. LLM-produced when possible; padded
      from the raw ``query`` when the LLM returns fewer than 3. Duplicates
      are made distinct by suffixing the duplicate itself.
    - When the question contains quoted phrases, clean loose quotes and
      contradictions from model variants, then append only missing phrases
      in question order, preserving exclusions.
    - When ``previous_query`` is set, the expansion prompt steers the LLM
      toward *new* dimensions relative to the prior topic. Empty string is
      coerced to ``None`` — no chaining, baseline prompt path.
    - Fallback to ``[query]`` when ``llm_manager`` is ``None`` or the LLM
      call raises.
    - Structural hardening only, not full injection defense: a fixed list of
      the prompt template's own tag literals (e.g. ``</query>``,
      ``</CURRENT_CONTEXT>``) is stripped from ``query`` and ``previous_query``
      before rendering (logged at DEBUG when any literal is removed), so a
      crafted input can't terminate a delimiter and pose as a new section. Any
      other adversarial content in the body still reaches the LLM as-is —
      callers must not treat the returned queries as trusted.
    """
    # Defensive re-coercion: surface entry points also coerce, but direct
    # in-process callers (tests, notebooks) bypass the boundary.
    previous_query = previous_query or None

    if llm_manager is None:
        return [query]

    schema = {
        "type": "object",
        "properties": {
            "queries": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    f"Array of exactly {_NUM_WEB_QUERIES} "
                    "DuckDuckGo search queries"
                ),
            },
        },
        "required": ["queries"],
        "additionalProperties": False,
    }

    current_year = datetime.now().year
    prompt = prompts.WEBSEARCH_EXPANSION_USER.format(
        current_year=current_year,
        context_lines=_build_context_lines(query, previous_query),
        instructions_block=_build_instructions_block(previous_query),
        follow_up_examples=_build_follow_up_examples(current_year, previous_query),
    )

    try:
        llm = llm_manager.get_utility_provider()
        # No explicit timeout — provider uses its default.
        result = await llm.complete_structured(
            prompt=prompt,
            json_schema=schema,
            system=prompts.WEBSEARCH_EXPANSION_SYSTEM,
            max_completion_tokens=_WEB_EXPANSION_TOKENS,
        )
        raw_queries = result.get("queries", []) or []
    except Exception as e:
        logger.warning(
            f"Websearch query expansion failed: {e}, using original query only"
        )
        return [query]

    queries = [q.strip() for q in raw_queries if isinstance(q, str) and q.strip()]
    if queries:
        queries = queries[:_NUM_WEB_QUERIES]
        user_phrases = _question_phrases(query)
        if user_phrases:
            repaired = [_repair_quotes(q, query, user_phrases) for q in queries]
            repaired_count = sum(q != r for q, r in zip(queries, repaired))
            if repaired_count:
                logger.debug(f"Repaired {repaired_count} expansion variant(s)")
            queries = repaired
    else:
        # The raw fallback isn't a model variant and must not be repaired.
        queries = [query]

    # Pad to exactly 3 using the raw query when the model returned fewer.
    while len(queries) < _NUM_WEB_QUERIES:
        if len(queries) == 1:
            queries.append(f"{query} {current_year}")
        else:
            queries.append(f"{query} best practices")

    queries = _distinct_queries(queries, current_year)
    logger.debug(f"Websearch expanded into {len(queries)} queries: {queries}")
    return queries
