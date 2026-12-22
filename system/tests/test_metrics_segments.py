"""SI-038/SI-185: per-segment prompt bytes, cache-read and cost attribution."""

from agentsctl import metrics

BREAKPOINT = metrics.CACHE_BREAKPOINT


def test_empty_prompt_reports_zero_segments():
    segments = metrics.prompt_segments("", cache_read_tokens=0)
    assert set(segments) == set(metrics.PROMPT_SEGMENTS)
    assert all(
        item
        == {
            "bytes": 0,
            "cache_read": 0,
            "fresh_tokens_est": 0,
            "est_usd": 0.0,
        }
        for item in segments.values()
    )


def test_segments_sum_to_prompt_bytes():
    prompt = (
        "# Run context\nsystem rules\n"
        + BREAKPOINT
        + "\n# Run\n- project: none\n\n# Inbox message\n\n<body>\nhello\n</body>\n"
        "\n# Memory\n\n## Relevant durable facts\nfact\n\n# Output path\n\nresult.json\n"
    )
    segments = metrics.prompt_segments(prompt, cache_read_tokens=0)
    assert segments["system"]["bytes"] == len(
        ("# Run context\nsystem rules\n" + BREAKPOINT).encode("utf-8")
    )
    assert segments["memory"]["bytes"] > 0
    assert segments["history"]["bytes"] > 0
    assert metrics_sum(segments) == len(prompt.encode("utf-8"))


def metrics_sum(segments):
    return sum(item["bytes"] for item in segments.values())


def test_cache_read_allocated_exactly_and_proportionally():
    prompt = "a" * 100 + BREAKPOINT + "b" * 300 + "\n# Memory\n" + "c" * 100
    segments = metrics.prompt_segments(
        prompt, cache_read_tokens=1000, tool_result_bytes=400
    )
    total = sum(item["cache_read"] for item in segments.values())
    assert total == 1000
    assert segments["tool_results"]["cache_read"] == 423  # 400/949 floor plus remainder
    assert segments["system"]["cache_read"] == 146  # 139/949 floor


def test_normalise_segments_tolerates_missing_and_malformed():
    zeros = metrics.normalise_segments(None)
    assert all(
        item
        == {
            "bytes": 0,
            "cache_read": 0,
            "fresh_tokens_est": 0,
            "est_usd": 0.0,
        }
        for item in zeros.values()
    )
    mixed = metrics.normalise_segments(
        {
            "system": {"bytes": 12, "fresh_tokens_est": 3, "est_usd": 0.25},
            "memory": 5,
        }
    )
    assert mixed["system"] == {
        "bytes": 12,
        "cache_read": 0,
        "fresh_tokens_est": 3,
        "est_usd": 0.25,
    }
    assert mixed["memory"] == {
        "bytes": 5,
        "cache_read": 0,
        "fresh_tokens_est": 0,
        "est_usd": 0.0,
    }
    assert mixed["history"] == {
        "bytes": 0,
        "cache_read": 0,
        "fresh_tokens_est": 0,
        "est_usd": 0.0,
    }
