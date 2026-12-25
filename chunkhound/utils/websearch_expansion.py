"""LLM-driven websearch query expansion.

Kept out of ``websearch_core.py`` so that module stays LLM-agnostic.
"""

from __future__ import annotations

import re
from datetime import datetime

from loguru import logger

from chunkhound.llm_manager import LLMManager
from chunkhound.services import prompts

_WEB_EXPANSION_TOKENS = 800
_NUM_WEB_QUERIES = 3

# Group 2 is None for an inch mark (27"). A quote after a digit still opens a term
# when it encloses code: Vue 3"<script setup>". An inch mark takes the hyphens after
# it along, so clearing 27"-inch does not leave the exclusion -inch.
_QUOTE_RE = re.compile(
    r'(?<=[\d¼½¾])"(?!\w|(?:--|</?|#\[?|[@$.])[A-Za-z][^"]*'
    r'(?<=[A-Za-z>)\]}])")-*|'
    r'((?:(?<![^\s(\[{])-)?(?:(?<![A-Za-z])[A-Za-z]+:)?)"([^"]*)"'
)


def _quoted_terms(text: str) -> list[tuple[str, str]]:
    """Return the operator (``-``, ``site:``) and text of each quoted term."""
    return [
        (operator, term)
        for operator, quoted in _QUOTE_RE.findall(text)
        if (term := quoted.strip())
    ]


def _restore_terms(variant: str, terms: list[tuple[str, str]]) -> str:
    """Return the model query with every quoted term of the question in it."""
    cleaned = _QUOTE_RE.sub(lambda m: " " if m[2] is None else m[0], variant)
    if cleaned.count('"') % 2:
        # Pairs are read left to right, so only the last quote is open. Words with a
        # hyphen after it may be quoted flags; without the quote they would exclude.
        head, _, tail = cleaned.rpartition('"')
        cleaned = f"{head.rstrip('-')} {re.sub(r'(?<!\S)-\S*', ' ', tail)}"
    for operator, term in terms:
        if operator in ("", "-"):
            # Requiring and excluding the same text would return no results.
            opposite = "" if operator else "-"
            text = re.escape(term)
            cleaned = re.sub(
                rf'(?<![^\s(\[{{]){opposite}(?:"\s*{text}\s*"-*|{text}(?!\S))',
                " ",
                cleaned,
                flags=re.IGNORECASE,
            )
    if cleaned != variant:
        cleaned = " ".join(cleaned.split())

    kept = _quoted_terms(cleaned)
    missing = [
        f'{operator}"{term}"'
        for operator, term in terms
        # A longer required phrase ("React 19.1" for "React 19") also counts.
        if not any(
            op == operator and (term == text or (not operator and term in text))
            for op, text in kept
        )
    ]
    return " ".join([cleaned, *missing]).strip()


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
    - Success: exactly 3 distinct queries — the shape the LLM prompt asks for
      (primary + temporal + best-practices). LLM-produced when possible;
      padded from the raw ``query`` (year-tagged, then best-practices) when
      the LLM returns fewer than 3. Duplicates are made distinct with suffixes.
    - When the question contains quoted terms, keep every model query.
      Remove terms that contradict the question and unclear quotes, and
      append missing quoted terms in question order with their operators.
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
    if not queries:
        queries = [query]
    else:
        queries = queries[:_NUM_WEB_QUERIES]
        terms = list(dict.fromkeys(_quoted_terms(query)))
        if terms:
            queries = [_restore_terms(q, terms) for q in queries]

    # Pad to exactly 3 using the raw query when the model returned fewer.
    while len(queries) < _NUM_WEB_QUERIES:
        if len(queries) == 1:
            queries.append(f"{query} {current_year}")
        else:
            queries.append(f"{query} best practices")

    # Keep three searches: the search layer drops equal queries.
    distinct: list[str] = []
    for q in queries:
        candidates = (q, f"{q} {current_year}", f"{q} best practices")
        distinct.append(
            next(candidate for candidate in candidates if candidate not in distinct)
        )

    logger.debug(f"Websearch expanded into {len(distinct)} queries: {distinct}")
    return distinct
