"""Autonomous agent loop: observe -> decide -> act, until the goal is met.

Give MicroOS a goal ("find the cheapest flight to Lisbon next Friday") and it
drives the browser toward it: read the page, ask a decider what to do next, do
it, read again, repeat -- until the decider says done or a step budget runs out.

The decider is pluggable, like the vision locator: MicroOS holds no LLM keys, so
it doesn't embed a model. It POSTs the goal, the current page and the history so
far to a decider endpoint you configure (MICROOS_AGENT_URL) and expects back the
next action. Any model that speaks the contract drives the loop.

Decider contract (request JSON):
    {goal, step, url, observation, history: [{action, result}]}
Decider response (one action):
    {"op": "goto", "url": "...", "browser": true}
    {"op": "act", "action": "click|fill|type|key|scroll", "ref": N | "vision": "...",
                  "text": "...", "key": "Enter", "dy": 600}
    {"op": "done", "answer": "..."}

The loop itself is model-agnostic control flow: a step budget, a stuck-detector
(it stops if the decider keeps proposing the same action), and a short history
so the decider has context without MicroOS keeping any state of its own.
"""

from __future__ import annotations

import json
import os

import httpx

_decider = None  # in-process seam: async fn(payload)->action dict


def set_decider(fn) -> None:
    global _decider
    _decider = fn


def decider_url() -> str:
    return os.getenv("MICROOS_AGENT_URL", "").strip()


def enabled() -> bool:
    return _decider is not None or bool(decider_url())


async def decide(payload: dict, *, transport=None) -> dict:
    """Ask the configured decider for the next action."""
    if _decider is not None:
        return await _decider(payload)
    if not decider_url():
        return {"op": "done", "answer": "", "error": "no decider configured (set MICROOS_AGENT_URL)"}
    try:
        async with httpx.AsyncClient(timeout=60.0, transport=transport) as c:
            r = await c.post(decider_url(), json=payload)
        if r.status_code >= 400:
            return {"op": "done", "answer": "", "error": f"decider HTTP {r.status_code}"}
        return r.json()
    except Exception as e:  # noqa: BLE001
        return {"op": "done", "answer": "", "error": f"{type(e).__name__}: {e}"[:200]}


def _fingerprint(action: dict) -> str:
    """A stable key for 'the same action again', for the stuck-detector."""
    return json.dumps(
        {k: action.get(k) for k in ("op", "action", "url", "ref", "vision", "text", "key", "dy")},
        sort_keys=True,
    )


async def run(goal: str, *, observe, execute, decide_fn=None,
              max_steps: int = 12, stuck_after: int = 3, transport=None) -> dict:
    """Drive observe/decide/execute until done, stuck, or out of budget.

    `observe()` -> {url, observation}. `execute(action)` -> {ok, summary, ...}.
    `decide_fn` defaults to the configured decider; injectable for tests."""
    decide_fn = decide_fn or (lambda p: decide(p, transport=transport))
    history: list[dict] = []
    trace: list[dict] = []
    last_fp = None
    last_obs = None
    repeats = 0
    max_steps = max(1, min(int(max_steps), 50))

    for step in range(max_steps):
        obs = await observe()
        obs_text = obs.get("observation", "")
        action = await decide_fn({
            "goal": goal, "step": step, "url": obs.get("url", ""),
            "observation": obs_text, "history": history,
        })
        op = str(action.get("op", "")).lower()
        if op == "done":
            return {"done": True, "answer": action.get("answer", ""), "steps": step,
                    "trace": trace, "error": action.get("error", "")}

        # Stuck only if the decider repeats the same action AND the page hasn't
        # moved -- a repeated scroll that keeps revealing new content is fine.
        fp = _fingerprint(action)
        repeats = repeats + 1 if (fp == last_fp and obs_text == last_obs) else 0
        last_fp, last_obs = fp, obs_text
        if repeats >= stuck_after:
            return {"done": False, "answer": "", "steps": step, "trace": trace,
                    "reason": f"stuck: same action with no page change {stuck_after}x"}

        result = await execute(action)
        trace.append({"step": step, "action": action, "result": result})
        # Keep history compact: the decider gets what it did and how it went,
        # not a growing transcript MicroOS would have to store.
        history.append({"action": action, "result": result.get("summary", "")[:500]})
        if len(history) > 20:
            history = history[-20:]

    return {"done": False, "answer": "", "steps": max_steps, "trace": trace,
            "reason": "max_steps reached"}
