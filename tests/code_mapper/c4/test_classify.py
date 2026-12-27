"""Classification voting, cost boundaries and delayed failure recovery."""

import asyncio
import json
import random
import re
from typing import Any

import httpx
import openai
import pytest
from google.genai import errors
from pydantic import BaseModel

from chunkhound.code_mapper.c4.classify import ClassifyItem, classify, tally
from chunkhound.code_mapper.c4.llm import C4Llm, RetryQueue, TransientStepError
from chunkhound.code_mapper.c4.merge import TitleRequest, title_relations
from chunkhound.code_mapper.c4.model import LockedClassification
from chunkhound.code_mapper.service import ApiKeyRejectedError
from chunkhound.llm_manager import LLMManager
from tests.code_mapper.c4.conftest import ScriptedLLM
from tests.code_mapper.c4.test_lockfile import sample_lock


def answer(**values: str | float | bool | None) -> dict[str, Any]:
    return {
        "classifications": [
            {"key": key, "value": value} for key, value in values.items()
        ]
    }


def items_from_prompt(prompt: str) -> list[dict[str, Any]]:
    return json.loads(prompt.split("\nItems:\n", 1)[1])


def _wrapped_gemini_refusal() -> RuntimeError:
    error = RuntimeError(
        "Gemini authentication failed: Forbidden. "
        "Check your API key at https://aistudio.google.com/apikey"
    )
    error.__context__ = errors.ClientError(
        403, {"error": {"code": 403, "message": "Forbidden"}}
    )
    return error


def _wrapped_rate_limit_with_refusal_code() -> RuntimeError:
    response = httpx.Response(
        429, request=httpx.Request("POST", "https://example.test/completions")
    )
    sdk_error = openai.RateLimitError(
        "rate limit", response=response, body={"code": 403}
    )
    error = RuntimeError(f"LLM structured completion failed: {sdk_error}")
    error.__cause__ = sdk_error
    return error


def _wrapped_status_error(status: int, message: str = "") -> RuntimeError:
    """Model the provider wrapper around a status reported by the SDK."""
    response = httpx.Response(
        status, request=httpx.Request("POST", "https://example.test/completions")
    )
    error_type = openai.AuthenticationError if status == 401 else openai.APIStatusError
    sdk_error = error_type(message, response=response, body=None)
    error = RuntimeError(f"LLM structured completion failed: {sdk_error}")
    error.__cause__ = sdk_error
    return error


@pytest.mark.parametrize(
    ("votes", "expected", "markers"),
    [
        (["storage_driver"] * 3, "storage_driver", ()),
        (["library", "library", "storage_driver"], "library", ("disputed",)),
        (["library", "external_system", "storage_driver"], "library", ("disputed",)),
        (["library", None, "external_system"], "library", ("disputed",)),
        (["storage_driver", None, "storage_driver"], "storage_driver", ()),
        (["external_system", "storage_driver", None], "library", ("disputed",)),
    ],
)
def test_dependency_vote_tally(votes, expected, markers) -> None:
    assert tally(votes, default="library") == (expected, markers)


async def test_override_wins(c4_llm_manager: LLMManager, scripted: ScriptedLLM) -> None:
    lock = sample_lock()
    lock.classifications["requests"] = LockedClassification(
        value="external_system", votes=["external_system"] * 3, markers=[]
    )
    lock.overrides.classifications["requests"] = "storage_driver"
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    result = await classify(
        [ClassifyItem("requests", "dependency", {})],
        llm=llm,
        lock=lock,
        retries=RetryQueue(),
    )
    assert result["requests"].value == "storage_driver"
    assert result["requests"].votes == ()
    assert llm.calls == 0
    assert not scripted.calls


async def test_locked_classification_skips_call(c4_llm_manager: LLMManager) -> None:
    lock = sample_lock()
    lock.classifications["requests"] = LockedClassification(
        value="library",
        votes=["library", "storage_driver", "library"],
        markers=["disputed"],
    )
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    result = await classify(
        [ClassifyItem("requests", "dependency", {})],
        llm=llm,
        lock=lock,
        retries=RetryQueue(),
    )
    assert result["requests"].value == "library"
    assert result["requests"].votes == ("library", "storage_driver", "library")
    assert result["requests"].markers == ("disputed",)
    assert not result["requests"].fallback
    assert llm.calls == 0


@pytest.mark.parametrize("manager_present", [True, False])
async def test_classify_trial_makes_no_calls(c4_llm_manager, manager_present) -> None:
    llm = C4Llm(
        c4_llm_manager if manager_present else None,
        concurrency=3,
        trial=manager_present,
    )
    queue = RetryQueue()
    result = await classify(
        [
            ClassifyItem("requests", "dependency", {}),
            ClassifyItem("web", "container", {}),
            ClassifyItem("db", "storage", {}),
        ],
        llm=llm,
        lock=None,
        retries=queue,
    )
    assert {key: value.value for key, value in result.items()} == {
        "requests": "library",
        "web": "no",
        "db": "no",
    }
    assert all(
        value.markers == ("not_classified", "trial") for value in result.values()
    )
    assert all(not value.fallback for value in result.values())
    assert await queue.drain() == 0
    assert llm.calls == 0
    with pytest.raises(RuntimeError, match="trial"):
        await llm.call("classify", BaseModel, "unused", provider="utility")


async def test_three_bundled_shuffled_rounds(c4_llm_manager, scripted) -> None:
    items = [
        ClassifyItem(str(i), "dependency", {"description": f"Package {i}"})
        for i in range(6)
    ]
    seen = []

    def respond(prompt):
        batch = items_from_prompt(prompt)
        seen.append(batch)
        return answer(**{item["key"]: "storage_driver" for item in batch})

    scripted.answers["classify"] = respond
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    result = await classify(items, llm=llm, lock=None, retries=queue, seed=12)
    assert llm.calls == 3
    for round_index, batch in enumerate(seen):
        expected = list(items)
        random.Random(12 + round_index).shuffle(expected)
        assert [item["key"] for item in batch] == [item.key for item in expected]
        assert {item["key"]: item["facts"] for item in batch} == {
            item.key: item.facts for item in items
        }
    assert all(
        value.value == "storage_driver"
        and value.votes == ("storage_driver",) * 3
        and not value.markers
        for value in result.values()
    )
    assert await queue.drain() == 0


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (TimeoutError(), "transient error"),
        (
            RuntimeError("Invalid JSON in structured output: malformed reply"),
            "rejected (invalid answer schema)",
        ),
        (
            RuntimeError(
                "LLM structured completion returned empty response from pi-cli"
            ),
            "transient error",
        ),
        (
            RuntimeError(
                "LLM structured completion returned empty response "
                "(finish_reason=stop, provider=openai, model=m). "
                "This may indicate a content filter, API error, or model refusal."
            ),
            "transient error",
        ),
        (
            RuntimeError(
                "LLM structured output returned empty response (status=completed)"
            ),
            "transient error",
        ),
        (
            RuntimeError("Gemini structured completion returned empty response"),
            "transient error",
        ),
        (
            RuntimeError(
                "Model did not return text content for structured output. "
                "Stop reason: end_turn"
            ),
            "transient error",
        ),
        (
            RuntimeError(
                "OpenCode CLI returned no text content. "
                "The model may have produced no output or only tool calls."
            ),
            "transient error",
        ),
        (
            RuntimeError("OpenCode CLI returned empty output (model=p/m)"),
            "transient error",
        ),
        (
            RuntimeError("pi-cli: no assistant message in output"),
            "transient error",
        ),
    ],
)
async def test_failed_round_uses_remaining_votes(
    c4_llm_manager, scripted, error, outcome
) -> None:
    replies = iter(
        [answer(requests="storage_driver"), error, answer(requests="library")]
    )

    def respond(prompt):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    scripted.answers["classify"] = respond
    queue = RetryQueue()
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    result = await classify(
        [ClassifyItem("requests", "dependency", {})], llm=llm, lock=None, retries=queue
    )
    assert llm.calls == 3
    assert result["requests"].value == "library"
    assert result["requests"].votes == ("storage_driver", None, "library")
    assert result["requests"].markers == ("disputed",)
    assert not result["requests"].fallback
    assert await queue.drain() == 0
    assert llm.calls == 3
    line = next(line for line in llm.report_lines() if line.startswith("C4 classify:"))
    assert f"#2 {outcome}" in line


async def test_delayed_retry_repeats_bundled_vote_operation(
    c4_llm_manager, scripted
) -> None:
    scripted.answers["classify"] = TimeoutError()
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    result = await classify(
        [ClassifyItem("requests", "dependency", {}), ClassifyItem("db", "storage", {})],
        llm=llm,
        lock=None,
        retries=queue,
    )
    assert llm.calls == 3  # Delayed until the rest of the pipeline has run.
    scripted.answers["classify"] = answer(requests="storage_driver", db="yes")
    assert await queue.drain() == 0
    assert llm.calls == 6  # Three bundled retry rounds, not three per candidate.
    assert result["requests"].value == "storage_driver"
    assert result["requests"].votes == ("storage_driver",) * 3
    assert result["db"].value == "yes"
    assert result["db"].votes == ("yes",) * 3
    assert all(not item.fallback for item in result.values())
    assert await queue.drain() == 0
    assert llm.calls == 6


@pytest.mark.parametrize(
    ("bad_answer", "reason"),
    [
        ({"classifications": []}, "no valid candidate votes"),
        (answer(extra="library"), "no valid candidate votes"),
        (
            {
                "classifications": [
                    {"key": "requests", "value": "library"},
                    {"key": "requests", "value": "storage_driver"},
                ]
            },
            "no valid candidate votes",
        ),
        (answer(requests="yes"), "no valid candidate votes"),
        (answer(requests="invented"), "no valid candidate votes"),
        ({"unexpected": []}, "invalid answer schema"),
        (answer(requests=None), "no valid candidate votes"),
        (answer(requests=42), "no valid candidate votes"),
        (
            {"classifications": [{"key": "requests", "value": ["library"]}]},
            "invalid answer schema",
        ),
        (
            {
                "classifications": [
                    {"key": "requests", "value": "library"},
                    {"key": "requests", "value": True},
                ]
            },
            "no valid candidate votes",
        ),
    ],
)
async def test_invalid_rounds_retry_then_fall_back(
    c4_llm_manager, scripted, bad_answer, reason
) -> None:
    scripted.answers["classify"] = bad_answer
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    result = await classify(
        [ClassifyItem("requests", "dependency", {})], llm=llm, lock=None, retries=queue
    )
    assert llm.calls == 3
    assert await queue.drain() == 1
    assert llm.calls == 6
    assert result["requests"].value == "library"
    assert result["requests"].votes == (None,) * 3
    assert result["requests"].markers == ("not_classified", "fallback")
    assert result["requests"].fallback
    line = next(line for line in llm.report_lines() if line.startswith("C4 classify:"))
    assert line.count(f"rejected ({reason})") == 6


@pytest.mark.parametrize("bad_value", ["saas", "", "yes", True, 42, 1.5, None])
async def test_invalid_vote_retries_only_its_key(
    c4_llm_manager, scripted, bad_value
) -> None:
    items = [
        ClassifyItem("requests", "dependency", {}),
        ClassifyItem("web", "container", {}),
        ClassifyItem("db", "storage", {}),
    ]
    values = {"requests": bad_value, "web": "yes", "db": "yes"}
    seen = []

    def respond(prompt: str) -> dict[str, Any]:
        keys = [item["key"] for item in items_from_prompt(prompt)]
        seen.append(sorted(keys))
        return answer(**{key: values[key] for key in keys})

    scripted.answers["classify"] = respond
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    result = await classify(items, llm=llm, lock=None, retries=queue)
    assert llm.calls == 3
    assert seen == [["db", "requests", "web"]] * 3
    assert set(result) == {"web", "db"}

    assert await queue.drain() == 1
    assert llm.calls == 6
    assert seen[3:] == [["requests"]] * 3
    for key in ("web", "db"):
        assert result[key].value == "yes"
        assert result[key].votes == ("yes",) * 3
        assert not result[key].fallback
    assert result["requests"].value == "library"
    assert result["requests"].votes == (None,) * 3
    assert result["requests"].markers == ("not_classified", "fallback")
    assert result["requests"].fallback


@pytest.mark.parametrize("fail_first_batch", [False, True])
async def test_batch_size_and_isolated_retry(
    c4_llm_manager, scripted, fail_first_batch
) -> None:
    items = [ClassifyItem(str(i), "dependency", {}) for i in range(53)]
    seen = []
    first = {str(i) for i in range(25)}

    def respond(prompt):
        keys = {item["key"] for item in items_from_prompt(prompt)}
        seen.append(keys)
        if fail_first_batch and keys == first and seen.count(first) <= 3:
            raise TimeoutError()
        return answer(**dict.fromkeys(keys, "external_system"))

    scripted.answers["classify"] = respond
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    result = await classify(items, llm=llm, lock=None, retries=queue)
    expected = [
        {str(i) for i in range(start, min(start + 25, 53))} for start in (0, 25, 50)
    ]
    assert seen == [keys for keys in expected for _ in range(3)]
    assert set(result) == {item.key for item in items} - (
        first if fail_first_batch else set()
    )
    assert await queue.drain() == 0
    assert seen == [keys for keys in expected for _ in range(3)] + (
        [first] * 3 if fail_first_batch else []
    )
    assert set(result) == {item.key for item in items}
    assert all(value.votes == ("external_system",) * 3 for value in result.values())


async def test_partial_votes_and_combined_missing_retry(c4_llm_manager, scripted):
    items = [ClassifyItem(str(i), "dependency", {}) for i in range(28)]
    missing = {"0", "25", "26"}
    seen = []

    def respond(prompt):
        keys = {item["key"] for item in items_from_prompt(prompt)}
        seen.append(keys)
        if keys == missing:
            return answer(**{"25": "external_system"})
        rows = answer(**dict.fromkeys(keys - missing, "storage_driver"))
        rows["classifications"].append({"key": "extra", "value": "yes"})
        if "1" in keys:
            rows["classifications"].extend(
                [
                    {"key": "1", "value": "storage_driver"},
                    {"key": "0", "value": "yes"},
                    {"key": "0", "value": "library"},
                ]
            )
        if "26" in keys:
            rows["classifications"].append({"key": "26", "value": "yes"})
        return rows

    scripted.answers["classify"] = respond
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    result = await classify(items, llm=llm, lock=None, retries=queue)
    assert set(result) == {item.key for item in items} - missing
    assert all(value.votes == ("storage_driver",) * 3 for value in result.values())
    assert len(seen) == 6
    assert await queue.drain() == 2
    assert seen[6:] == [missing] * 3
    assert result["25"].votes == ("external_system",) * 3
    for key in ("0", "26"):
        assert result[key].fallback
        assert result[key].markers == ("not_classified", "fallback")
        assert result[key].votes == (None,) * 3
    line = next(line for line in llm.report_lines() if line.startswith("C4 classify:"))
    assert "9 attempts" in line
    assert "accepted (24 of 25 keys valid)" in line
    assert "missing keys: 3 candidates" in line


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (TimeoutError(), "transient error"),
        (
            RuntimeError("Invalid JSON in structured output: malformed reply"),
            "rejected (invalid answer schema)",
        ),
        (
            RuntimeError(
                "LLM structured completion returned empty response from pi-cli"
            ),
            "transient error",
        ),
        pytest.param(_wrapped_status_error(403), "refused (HTTP 403)", id="http-403"),
        pytest.param(
            _wrapped_gemini_refusal(), "refused (HTTP 403)", id="gemini-http-403"
        ),
        pytest.param(_wrapped_status_error(429), "transient error", id="http-429"),
        pytest.param(
            _wrapped_rate_limit_with_refusal_code(),
            "transient error",
            id="http-429-body-code-403",
        ),
        pytest.param(_wrapped_status_error(503), "transient error", id="http-503"),
    ],
)
async def test_all_failed_rounds_fallback_per_item(
    c4_llm_manager, scripted, error, outcome
) -> None:
    scripted.answers["classify"] = error
    queue = RetryQueue()
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    result = await classify(
        [ClassifyItem("requests", "dependency", {}), ClassifyItem("db", "storage", {})],
        llm=llm,
        lock=None,
        retries=queue,
    )
    assert llm.calls == 3
    assert not result
    assert await queue.drain() == 2
    assert result["requests"].value == "library"
    assert result["db"].value == "no"
    assert all(item.fallback for item in result.values())
    assert await queue.drain() == 0
    assert llm.calls == 6
    line = next(line for line in llm.report_lines() if line.startswith("C4 classify:"))
    assert line.count(outcome) == 6
    assert f"{outcome}, fallback" in line


@pytest.mark.parametrize("delayed", [False, True], ids=["initial", "delayed"])
@pytest.mark.parametrize("message", ["", "Invalid API key"], ids=["empty", "key"])
async def test_classify_rejected_api_key_aborts_without_fallback(
    c4_llm_manager: LLMManager, scripted: ScriptedLLM, delayed: bool, message: str
) -> None:
    error = _wrapped_status_error(401, message)
    scripted.answers["classify"] = TimeoutError() if delayed else error
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    items = [ClassifyItem("requests", "dependency", {})]
    if delayed:
        result = await classify(items, llm=llm, lock=None, retries=queue)
        scripted.answers["classify"] = error
        with pytest.raises(ApiKeyRejectedError, match="API key") as rejected:
            await queue.drain()
        assert not result
    else:
        with pytest.raises(ApiKeyRejectedError, match="API key") as rejected:
            await classify(items, llm=llm, lock=None, retries=queue)
    assert rejected.value.__cause__ is error
    assert await queue.drain() == 0


async def test_titles_propagate_rejected_api_key_without_fallback(
    c4_llm_manager: LLMManager, scripted: ScriptedLLM
) -> None:
    error = _wrapped_status_error(401)
    scripted.answers["titles"] = error
    llm = C4Llm(c4_llm_manager, concurrency=1, trial=False)
    queue = RetryQueue()
    with pytest.raises(ApiKeyRejectedError, match="API key") as rejected:
        await title_relations(
            container="shop",
            pending={
                "fingerprint": TitleRequest(
                    from_name="Orders",
                    from_description="Handles orders.",
                    to_name="Storage",
                    to_description="Keeps data.",
                    kinds={"import": 1},
                    targets=("db/store.py",),
                )
            },
            llm=llm,
            retries=queue,
        )
    assert rejected.value.__cause__ is error
    assert await queue.drain() == 0
    assert llm.calls == 1


@pytest.mark.parametrize("delayed", [False, True])
@pytest.mark.parametrize(
    "error",
    [
        ValueError("bad config"),
        RuntimeError("pi-cli: 401 Unauthorized"),
        RuntimeError("pi-cli: insufficient quota"),
        RuntimeError(
            "OpenCode CLI command failed (exit 1): model not found (model=p/m)"
        ),
        RuntimeError(
            "OpenCode CLI exhausted retry budget before plain-text fallback (model=p/m)"
        ),
        RuntimeError(
            "LLM structured completion returned empty response "
            "(finish_reason=stop, provider=openrouter, model=m, capability=rejected). "
            "This provider/model may be unable to disable reasoning for "
            "structured calls, so structured output cannot be relied on. "
            "Configure a different model for structured calls "
            "(`llm.utility_model` for utility stages, or the synthesis "
            "model for synthesis stages)."
        ),
        RuntimeError("LLM structured output returned empty response (status=failed)"),
        RuntimeError(
            "OpenCode CLI command failed (exit 1): model not found "
            "(command=opencode run, model=openai/returned empty response, format=json)"
        ),
    ],
)
async def test_non_transient_errors_propagate(
    c4_llm_manager, scripted, delayed, error: Exception
) -> None:
    scripted.answers["classify"] = TimeoutError() if delayed else error
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    queue = RetryQueue()
    if delayed:
        await classify(
            [ClassifyItem("requests", "dependency", {})],
            llm=llm,
            lock=None,
            retries=queue,
        )
        scripted.answers["classify"] = error
        with pytest.raises(type(error), match=re.escape(str(error))):
            await queue.drain()
    else:
        with pytest.raises(type(error), match=re.escape(str(error))):
            await classify(
                [ClassifyItem("requests", "dependency", {})],
                llm=llm,
                lock=None,
                retries=queue,
            )


async def test_retry_queue_applies_once_and_only_recovers_transient_errors() -> None:
    queue = RetryQueue()
    applied = []

    async def recover():
        return "recovered"

    async def fail():
        raise TransientStepError("timeout")

    queue.defer(
        "good",
        recover,
        lambda: "wrong",
        lambda result, fallback: applied.append((result, fallback)),
    )
    queue.defer(
        "bad",
        fail,
        lambda: "fallback",
        lambda result, fallback: applied.append((result, fallback)),
    )
    assert await queue.drain() == 1
    assert applied == [("recovered", False), ("fallback", True)]
    assert await queue.drain() == 0
    assert len(applied) == 2


async def test_llm_jobs_limit_is_shared_across_steps(
    c4_llm_manager, scripted, monkeypatch
) -> None:
    class Response(BaseModel):
        value: str

    active = 0
    peak = 0

    async def respond(**kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"value": "ok"}

    monkeypatch.setattr(scripted, "complete_structured", respond)
    llm = C4Llm(c4_llm_manager, concurrency=2, trial=False)
    await asyncio.gather(
        *(
            llm.call("classify", Response, "prompt", provider=provider)
            for provider in ("utility", "synthesis") * 3
        )
    )
    assert peak == 2
    assert llm.calls == 6


async def test_mixed_candidates_only_send_unknown_keys(
    c4_llm_manager, scripted
) -> None:
    lock = sample_lock()
    lock.overrides.classifications["requests"] = "storage_driver"
    seen = []
    replies = iter(
        [
            answer(web="yes", db="yes"),
            answer(web="no", db="yes"),
            answer(web="no", db="yes"),
        ]
    )

    def respond(prompt):
        seen.append({item["key"] for item in items_from_prompt(prompt)})
        return next(replies)

    scripted.answers["classify"] = respond
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=False)
    result = await classify(
        [
            ClassifyItem("requests", "dependency", {}),
            ClassifyItem("web", "container", {}),
            ClassifyItem("db", "storage", {}),
        ],
        llm=llm,
        lock=lock,
        retries=RetryQueue(),
    )
    assert seen == [{"web", "db"}] * 3
    assert result["requests"].value == "storage_driver"
    assert result["db"].value == "yes"
    assert not result["db"].markers
    assert result["web"].value == "no"
    assert result["web"].markers == ("disputed",)


async def test_trial_reuses_lock_and_overrides(c4_llm_manager) -> None:
    lock = sample_lock()
    lock.classifications["requests"] = LockedClassification(
        value="external_system", votes=["external_system"] * 3, markers=[]
    )
    lock.overrides.classifications["db"] = "yes"
    llm = C4Llm(c4_llm_manager, concurrency=3, trial=True)
    result = await classify(
        [
            ClassifyItem("requests", "dependency", {}),
            ClassifyItem("db", "storage", {}),
            ClassifyItem("web", "container", {}),
        ],
        llm=llm,
        lock=lock,
        retries=RetryQueue(),
    )
    assert result["requests"].value == "external_system"
    assert result["requests"].votes == ("external_system",) * 3
    assert result["db"].value == "yes"
    assert not result["db"].markers
    assert result["web"].value == "no"
    assert result["web"].markers == ("not_classified", "trial")
    assert llm.calls == 0
