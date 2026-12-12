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

_QUOTE_RE = re.compile(r'"([^"]*)"')


def _extract_quoted_phrases(q: str) -> list[str]:
    """Nonblank contents of double-quoted substrings (excluding the quotes)."""
    return [phrase for phrase in _QUOTE_RE.findall(q) if phrase.strip()]


def _preserves_quotes(variant: str, user_quotes: list[str]) -> bool:
    """Whether every user phrase occurs inside a quoted substring of the variant."""
    variant_quotes = _extract_quoted_phrases(variant)
    if not variant_quotes:
        return False
    # Substring, not equality: a variant that quotes a tighter phrase (e.g.
    # "React 19.1" for the user's "React 19") still preserves the intent.
    return all(any(uq in vq for vq in variant_quotes) for uq in user_quotes)


def _repair_quotes(variant: str, user_quotes: list[str]) -> str:
    """Append missing phrases, removing an unmatched quote before the first."""
    repaired = False
    for phrase in user_quotes:
        if not _preserves_quotes(variant, [phrase]):
            if not repaired and variant.count('"') % 2:
                index = variant.rfind('"')
                variant = variant[:index] + variant[index + 1 :]
            variant += f' "{phrase}"'
            repaired = True
    return variant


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
    - Success: exactly 3 queries — the shape the LLM prompt asks for
      (primary + temporal + best-practices). LLM-produced when possible;
      padded from the raw ``query`` (year-tagged, then best-practices) when
      the LLM returns fewer than 3.
    - Individual variants that drop the query's quoted phrases are repaired
      in place by appending only the missing phrases in question order.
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
    queries = queries[:_NUM_WEB_QUERIES]

    # Repair missing quoted phrases without discarding model variants.
    user_quotes = _extract_quoted_phrases(query)
    if user_quotes:
        repaired = [_repair_quotes(q, user_quotes) for q in queries]
        repaired_count = sum(q != r for q, r in zip(queries, repaired))
        if repaired_count:
            logger.debug(
                f"Repaired {repaired_count} expansion variant(s) "
                "that lost quoted phrases"
            )
        queries = repaired

    # Pad to exactly 3 using the raw query when the model returned fewer.
    while len(queries) < _NUM_WEB_QUERIES:
        if len(queries) == 1:
            queries.append(f"{query} {current_year}")
        else:
            queries.append(f"{query} best practices")

    logger.debug(f"Websearch expanded into {len(queries)} queries: {queries}")
    return queries
