"""llm-emu's own tests (test plan §2.2): scripted answers, faults, request log, token counts, control API."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.emulators.llm_emu.__main__ import build_configs
from tests.emulators.llm_emu.app import Emulator, create_emulator
from tests.emulators.llm_emu.engine import token_count


@pytest.fixture
def emulator() -> Emulator:
    return create_emulator()


@pytest.fixture
async def api(emulator: Emulator) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=emulator.api), base_url="http://emu"
    ) as client:
        yield client


@pytest.fixture
async def control(emulator: Emulator) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=emulator.control), base_url="http://ctl"
    ) as client:
        yield client


def _chat(
    system: str = "step: scope", user: str = "changed files", tools: tuple[str, ...] = ("submit_scope",)
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "m",
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": 100,
    }
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": name, "parameters": {}}} for name in tools]
    return body


async def _ask(api: httpx.AsyncClient, body: dict[str, Any] | None = None) -> httpx.Response:
    return await api.post("/v1/chat/completions", json=body or _chat())


async def _scenario(control: httpx.AsyncClient, *rules: dict[str, Any]) -> None:
    response = await control.post("/_emu/scenarios", json={"rules": list(rules)})
    assert response.status_code == 200, response.text


async def _faults(control: httpx.AsyncClient, *faults: dict[str, Any]) -> None:
    response = await control.post("/_emu/faults", json=list(faults))
    assert response.status_code == 200, response.text


# ── scripted answers ─────────────────────────────────────────────────────────


async def test_text_reply(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "hello"}]})
    response = await _ask(api)
    body = response.json()
    assert response.status_code == 200
    assert body["choices"][0] == {
        "index": 0,
        "message": {"role": "assistant", "content": "hello"},
        "finish_reason": "stop",
    }
    assert response.headers["x-request-id"] == "emu-req-1"


async def test_tool_call_reply(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(
        control, {"replies": [{"tool_calls": [{"name": "submit_scope", "arguments": {"affected": []}}]}]}
    )
    choice = (await _ask(api)).json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    (call,) = choice["message"]["tool_calls"]
    assert call == {
        "id": "call_1_1",
        "type": "function",
        "function": {"name": "submit_scope", "arguments": '{"affected": []}'},
    }


async def test_replies_are_used_in_order_and_the_last_repeats(
    api: httpx.AsyncClient, control: httpx.AsyncClient
) -> None:
    await _scenario(control, {"replies": [{"text": "one"}, {"text": "two"}]})
    texts = [(await _ask(api)).json()["choices"][0]["message"]["content"] for _ in range(3)]
    assert texts == ["one", "two", "two"]


async def test_finish_override(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "cut", "finish": "length"}]})
    assert (await _ask(api)).json()["choices"][0]["finish_reason"] == "length"


@pytest.mark.parametrize(
    ("match", "body", "matched"),
    [
        ({"system_contains": "scope"}, _chat(system="step: scope"), True),
        ({"system_contains": "verify"}, _chat(system="step: scope"), False),
        ({"message_contains": "changed"}, _chat(user="changed files"), True),
        ({"message_contains": "nothing"}, _chat(user="changed files"), False),
        ({"has_tool": "submit_scope"}, _chat(tools=("submit_scope",)), True),
        ({"has_tool": "submit_scope"}, _chat(tools=()), False),
        ({"protocol": "openai_chat"}, _chat(), True),
        ({"protocol": "anthropic"}, _chat(), False),
        ({"request_index": 1}, _chat(), True),
        ({"request_index": 2}, _chat(), False),
        ({"system_contains": "scope", "has_tool": "missing"}, _chat(), False),  # all conditions must hold
    ],
)
async def test_rule_matching(
    api: httpx.AsyncClient,
    control: httpx.AsyncClient,
    match: dict[str, Any],
    body: dict[str, Any],
    matched: bool,
) -> None:
    await _scenario(control, {"match": match, "replies": [{"text": "matched"}]})
    response = await _ask(api, body)
    assert (response.status_code == 200) is matched


async def test_first_matching_rule_wins(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(
        control,
        {"match": {"system_contains": "verify"}, "replies": [{"text": "verify"}]},
        {"match": {"system_contains": "step"}, "replies": [{"text": "general"}]},
        {"replies": [{"text": "fallback"}]},
    )
    assert (await _ask(api, _chat(system="step: verify"))).json()["choices"][0]["message"][
        "content"
    ] == "verify"
    assert (await _ask(api, _chat(system="step: scope"))).json()["choices"][0]["message"][
        "content"
    ] == "general"
    assert (await _ask(api, _chat(system="other"))).json()["choices"][0]["message"]["content"] == "fallback"


async def test_the_last_message_is_the_last_user_or_tool_message(
    api: httpx.AsyncClient, control: httpx.AsyncClient
) -> None:
    await _scenario(control, {"match": {"message_contains": "tool output"}, "replies": [{"text": "ok"}]})
    body = _chat()
    body["messages"] += [
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "tool", "tool_call_id": "c", "content": "tool output"},
    ]
    assert (await _ask(api, body)).status_code == 200


async def test_unmatched_request_is_a_409(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    response = await _ask(api)
    assert response.status_code == 409
    assert "no scenario rule matched request 1" in response.json()["error"]["message"]


async def test_a_new_scenario_restarts_the_reply_order(
    api: httpx.AsyncClient, control: httpx.AsyncClient
) -> None:
    rule = {"replies": [{"text": "one"}, {"text": "two"}]}
    await _scenario(control, rule)
    await _ask(api)
    await _scenario(control, rule)
    assert (await _ask(api)).json()["choices"][0]["message"]["content"] == "one"


# ── faults ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "status", "code"),
    [
        ("quota_exhausted", 429, "insufficient_quota"),
        ("auth", 401, "invalid_api_key"),
        ("permission", 403, "model_not_found"),
        ("server_error", 500, "server_error"),
        ("overloaded", 503, "overloaded"),
        ("context_too_long", 400, "context_length_exceeded"),
        ("invalid_request", 400, "invalid_request_error"),
    ],
)
async def test_error_faults(
    api: httpx.AsyncClient, control: httpx.AsyncClient, kind: str, status: int, code: str
) -> None:
    await _scenario(control, {"replies": [{"text": "ok"}]})
    await _faults(control, {"kind": kind})
    response = await _ask(api)
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert (await _ask(api)).status_code == 200  # times defaults to 1


async def test_rate_limit_fault_sends_retry_after(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _faults(control, {"kind": "rate_limited", "retry_after_s": 2.5}, {"kind": "rate_limited"})
    first, second = await _ask(api), await _ask(api)
    assert (first.status_code, first.headers["retry-after"]) == (429, "2.5")
    assert second.headers["retry-after"] == "1"


async def test_malformed_json_fault(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _faults(control, {"kind": "malformed_json"})
    response = await _ask(api)
    assert response.status_code == 200
    with pytest.raises(ValueError):
        json.loads(response.content)


async def test_invalid_tool_arguments_fault(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "plain"}]})
    await _faults(control, {"kind": "invalid_tool_arguments"})
    (call,) = (await _ask(api)).json()["choices"][0]["message"]["tool_calls"]
    assert call["function"] == {"name": "submit_scope", "arguments": "{not json"}


async def test_slow_fault_still_answers(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "late"}]})
    await _faults(control, {"kind": "slow", "delay_s": 0.01})
    assert (await _ask(api)).json()["choices"][0]["message"]["content"] == "late"


async def test_hang_fault_never_answers(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _faults(control, {"kind": "hang"})
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await _ask(api)


async def test_a_hang_body_holds_the_last_byte_until_released(
    api: httpx.AsyncClient, control: httpx.AsyncClient
) -> None:
    # F-FAIL-11: the review process holds a large answer for as long as the test needs
    await _scenario(control, {"replies": [{"text": "the whole answer"}]})
    await _faults(control, {"kind": "hang_body"})
    asked = asyncio.create_task(_ask(api))
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await asyncio.shield(asked)
    assert (await control.post("/_emu/release")).status_code == 200
    answer = await asked
    assert (
        answer.status_code == 200 and answer.json()["choices"][0]["message"]["content"] == "the whole answer"
    )
    assert (await _ask(api)).status_code == 200  # the fault was used up: the next one answers at once


async def test_a_hang_answers_once_released_and_a_later_one_hangs_again(
    api: httpx.AsyncClient, control: httpx.AsyncClient
) -> None:
    # integration tests hold a review step until they have done what they test (plan T12, 2026-12-23)
    await _scenario(control, {"replies": [{"text": "held"}]})
    await _faults(control, {"kind": "hang", "times": 2})
    held = asyncio.create_task(_ask(api))
    await (await control.get("/_emu/requests", params={"after": 0})).aread()  # it has arrived
    assert not held.done()
    (await control.post("/_emu/release")).raise_for_status()
    assert (await held).json()["choices"][0]["message"]["content"] == "held"
    again = asyncio.create_task(_ask(api))
    await control.get("/_emu/requests", params={"after": 1})
    assert not again.done()
    (await control.post("/_emu/reset")).raise_for_status()  # a reset releases it too
    assert (await again).status_code == 409  # released into an emptied scenario


async def test_the_request_log_waits_for_a_request_after_the_given_count(
    api: httpx.AsyncClient, control: httpx.AsyncClient
) -> None:
    await _scenario(control, {"replies": [{"text": "ok"}]})
    assert (await control.get("/_emu/requests")).json()["requests"] == []  # without after: at once
    waiting = asyncio.create_task(control.get("/_emu/requests", params={"after": 0}))
    await asyncio.sleep(0)
    assert not waiting.done()
    await _ask(api)
    assert len((await waiting).json()["requests"]) == 1


async def test_fault_times_and_targeting(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "ok"}]})
    await _faults(
        control,
        {"kind": "overloaded", "times": 2, "match": {"system_contains": "verify"}},
        {"kind": "auth", "match": {"request_index": 5}},
    )
    statuses = [
        (await _ask(api, _chat(system=system))).status_code
        for system in ["scope", "verify", "verify", "verify", "scope"]
    ]
    assert statuses == [200, 503, 503, 200, 401]


async def test_fault_for_another_protocol_does_not_apply(
    api: httpx.AsyncClient, control: httpx.AsyncClient
) -> None:
    await _scenario(control, {"replies": [{"text": "ok"}]})
    await _faults(control, {"kind": "server_error", "match": {"protocol": "anthropic"}})
    assert (await _ask(api)).status_code == 200


async def test_invalid_request_body(api: httpx.AsyncClient) -> None:
    response = await api.post(
        "/v1/chat/completions", content=b"{nope", headers={"content-type": "application/json"}
    )
    assert response.status_code == 400


# ── log, tokens, control ─────────────────────────────────────────────────────


async def test_request_log_and_reset(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "ok"}]})
    await _ask(api, _chat(user="first"))
    await _ask(api, _chat(user="second"))
    log = (await control.get("/_emu/requests")).json()
    assert [entry["index"] for entry in log["requests"]] == [1, 2]
    assert log["requests"][1]["protocol"] == "openai_chat"
    assert log["requests"][1]["body"]["messages"][1]["content"] == "second"
    await control.post("/_emu/reset")
    assert (await control.get("/_emu/requests")).json() == {"requests": [], "max_in_flight": 0}
    assert (await _ask(api)).status_code == 409  # the scenario is gone too
    assert (await control.get("/_emu/requests")).json()["requests"][0]["index"] == 1  # numbering restarted


async def test_parallel_requests_are_counted(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "ok"}]})
    await _faults(control, {"kind": "slow", "delay_s": 0.02, "times": 3})
    await asyncio.gather(*(_ask(api) for _ in range(3)))
    assert (await control.get("/_emu/requests")).json()["max_in_flight"] == 3


async def test_token_counts_follow_the_fixed_rule(api: httpx.AsyncClient, control: httpx.AsyncClient) -> None:
    await _scenario(control, {"replies": [{"text": "x" * 9}]})
    body = _chat(system="s" * 10, user="u" * 30, tools=())
    usage = (await _ask(api, body)).json()["usage"]
    assert usage["prompt_tokens"] == token_count(40) == 10
    assert usage["completion_tokens"] == token_count(9) == 3


def test_token_rule() -> None:
    assert [token_count(n) for n in (0, 1, 4, 5, 8)] == [0, 1, 1, 2, 2]


@pytest.mark.parametrize(
    "payload",
    [{"rules": [{"replies": []}]}, {"rules": [{"replies": [{"text": "x"}], "bogus": 1}]}, {"rules": "x"}],
)
async def test_invalid_scenarios_are_rejected(control: httpx.AsyncClient, payload: dict[str, Any]) -> None:
    assert (await control.post("/_emu/scenarios", json=payload)).status_code == 422


@pytest.mark.parametrize("payload", [[{"kind": "meteor"}], [{"kind": "auth", "times": 0}], {"kind": "auth"}])
async def test_invalid_faults_are_rejected(control: httpx.AsyncClient, payload: object) -> None:
    assert (await control.post("/_emu/faults", json=payload)).status_code == 422


async def test_control_api_is_not_on_the_provider_port(api: httpx.AsyncClient) -> None:
    assert (await api.get("/_emu/requests")).status_code == 404


def test_server_configuration() -> None:
    provider, control = build_configs(["--host", "0.0.0.0", "--port", "9000", "--control-port", "9001"])
    assert (provider.host, provider.port, control.port) == ("0.0.0.0", 9000, 9001)
    with pytest.raises(SystemExit):
        build_configs(["--port", "9000", "--control-port", "9000"])


async def test_the_google_token_endpoint_for_vertex_service_accounts() -> None:
    """A service-account key with token_uri pointing at llm-emu gets a token through google-auth itself."""
    import google.oauth2.service_account
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    emu = create_emulator()

    async def send(method: str, url: str, body: Any, headers: Any) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=emu.api), base_url="http://llm-emu"
        ) as client:
            return await client.request(method, url, content=body, headers=headers)

    assert (await send("POST", "/token", b"grant_type=password", {})).status_code == 400
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    info = {
        "type": "service_account",
        "project_id": "proj",
        "private_key_id": "1",
        "private_key": pem.decode(),
        "client_email": "emu@proj.iam.gserviceaccount.com",
        "client_id": "1",
        "token_uri": "http://llm-emu/token",
    }
    credentials = google.oauth2.service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
        info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )

    class Session:  # google-auth's transport interface, over the in-process emulator
        def __call__(
            self, url: str, method: str = "GET", body: Any = None, headers: Any = None, **_: Any
        ) -> Any:
            response = asyncio.run(send(method, url, body, headers))

            class Answer:
                status = response.status_code
                data = response.content

            Answer.headers = dict(response.headers)  # type: ignore[attr-defined]
            return Answer()

    await asyncio.to_thread(credentials.refresh, Session())
    assert credentials.token == "emu-google-token"
