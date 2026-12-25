"""LLM-driven websearch query expansion.

Kept out of ``websearch_core.py`` so that module stays LLM-agnostic.
"""

from __future__ import annotations

import re
from datetime import datetime
from textwrap import shorten

from loguru import logger

from chunkhound.llm_manager import LLMManager
from chunkhound.services import prompts

_WEB_EXPANSION_TOKENS = 800
_NUM_WEB_QUERIES = 3

_EXCLUDE = r"(?<![^\s(\[{])-"
# Inch marks come first, but a closed code snippet after a digit is a phrase.
# Its closing quote must follow a letter or closing bracket; otherwise the quote
# may open the next phrase. Consuming trailing hyphens avoids creating exclusions.
_QUOTE_RE = re.compile(
    r'(?<=[\d¼½¾])"(?!\w|(?:--|</?|#\[?|[@$.])[A-Za-z][^"]*'
    r'(?<=[A-Za-z>)\]}])")-*|'
    rf'((?:{_EXCLUDE})?(?:(?<![A-Za-z])[A-Za-z]+:)?)"([^"]*)"-*|'
    r'"-*'
)


def _terms(text: str) -> list[tuple[str, str]]:
    return list(
        dict.fromkeys(
            (operator, term)
            for operator, quoted in _QUOTE_RE.findall(text)
            if (term := quoted.strip())
        )
    )


def _repair_quotes(variant: str, query: str, terms: list[tuple[str, str]]) -> str:
    required = {text for operator, text in terms if not operator}
    excluded = {text for operator, text in terms if operator == "-"}
    excluded_folded = {text.casefold() for text in excluded}
    original = variant

    if any(match[2] is None for match in _QUOTE_RE.finditer(variant)):
        literals = "|".join(
            rf'{re.escape(operator)}"\s*{re.escape(text)}\s*"'
            for operator, text in terms
        )
        pieces = re.split(rf"(?<![\d¼½¾])({literals})", variant)
        for index in range(0, len(pieces), 2):
            pieces[index] = _QUOTE_RE.sub(
                lambda match: " " if match[2] is None else match[0], pieces[index]
            )
        variant = "".join(pieces)

    loose_terms = excluded | {f"-{text}" for text in required}
    loose = "|".join(
        re.escape(text) for text in sorted(loose_terms, key=len, reverse=True)
    )
    contradictions = rf"{_QUOTE_RE.pattern}|(?<!\S)({loose or '(?!)'})(?!\S)"

    def remove_contradiction(match: re.Match[str]) -> str:
        if match[3] is not None:
            return " "
        if match[2] is not None:
            operator, text = match[1], match[2].strip()
            if operator == "-" and text in required:
                return " "
            if (
                not operator
                and text.casefold() in excluded_folded
                and text not in required
            ):
                return " "
        return match[0]

    variant = re.sub(contradictions, remove_contradiction, variant)
    if not re.search(r"\w", variant):
        excerpt = shorten(_QUOTE_RE.sub(" ", query), width=100, placeholder="")
        variant = re.sub(contradictions, remove_contradiction, excerpt)
    if variant != original:
        variant = re.sub(
            rf"{_QUOTE_RE.pattern}|(\s+)",
            lambda match: " " if match[3] is not None else match[0],
            variant,
        ).strip()

    # Check presence before appending, so overlapping terms stay independent.
    kept = _terms(variant)
    parts = [variant] if variant else []
    for operator, text in terms:
        if operator:
            present = (operator, text) in kept
        else:
            present = any(text in value for op, value in kept if not op.startswith("-"))
        if not present:
            parts.append(f'{operator}"{text}"')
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
    - When the question contains quoted terms, keep complete pairs unless
      directly contradicted and clean loose quotes and inch marks from model
      variants. Append only missing terms in question order with their
      original operators.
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
        terms = _terms(query)
        required = {text for operator, text in terms if not operator}
        terms = [(op, text) for op, text in terms if op != "-" or text not in required]
        if terms:
            repaired = [_repair_quotes(q, query, terms) for q in queries]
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
