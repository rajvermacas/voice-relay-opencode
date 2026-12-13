from __future__ import annotations

from voice_relay.services import _marked, budget


def test_cache_points_go_on_the_system_prompt_and_the_two_newest_texts() -> None:
    messages = [
        {"role": "system", "content": "prompt"},
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "reply"},
        {"role": "tool", "content": "result"},
        {"role": "user", "content": "new"},
    ]
    marked = [isinstance(message["content"], list) for message in _marked(messages)]
    assert marked == [True, False, True, False, True]


def test_the_budget_is_the_summary_point_not_the_model_window() -> None:
    assert budget(1_048_576) == 200_000  # a 1M model is still summarized at 200k
    assert budget(32_768) == 19_660  # a small window keeps room for the reply and the summary
    assert budget(None) == 120_000  # an unknown window is treated as a 200k one
