"""Advisory PR intent-overlap detection (SI-054).

Two open PRs in the same repo overlap when their fingerprints agree: they
change at least one path in common *and* their titles share meaningful
intent words. This is advisory only -- callers never fold it into ``ready``.

The conjunction matters: a shared ``README.md`` is not duplicate work, and two
"update docs" PRs touching different files are not either. Requiring both
signals keeps the report quiet enough to act on.
"""

from __future__ import annotations

import re

from . import claims

_TOKEN = re.compile(r"[a-z0-9]+")

# Words that carry no intent on their own.
_STOPWORDS = frozenset(
    """a an and are as at be by for from in into is it its of on or the this
    to via with we you our""".split()
)
# Verbs/nouns that appear in most PR titles; shared only by accident.
_GENERIC = frozenset(
    """add adds added adding update updates updated update fix fixes fixed fixing
    remove removes removed removing refactor refactors refactoring docs doc
    test tests testing pr wip chore feat feature bump revert merge branch
    implement implements implementing support""".split()
)

# Two shared intent words are enough; one is enough only for near-identical
# titles (e.g. "flaky renderer" vs "flaky renderer fix").
MIN_SHARED_INTENT = 2
SINGLE_TOKEN_SIMILARITY = 0.5


def intent_tokens(title: str) -> set[str]:
    """Meaningful lowercase words in a PR title.

    Normalization is SI-049's (:func:`claims.normalize_text`); this module only
    adds the intent vocabulary filters on top.
    """
    words = _TOKEN.findall(claims.normalize_text(title))
    return {
        word
        for word in words
        if len(word) > 2
        and not word.isdigit()
        and word not in _STOPWORDS
        and word not in _GENERIC
    }


def intent_similarity(left: set[str], right: set[str]) -> float:
    """Jaccard similarity of two intent token sets, in ``0.0``-``1.0``."""
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def changed_paths(files) -> set[str]:
    """Normalize a ``gh`` files payload to a set of repo-relative paths."""
    paths: set[str] = set()
    for item in files or []:
        path = item.get("path") or item.get("filename") if isinstance(item, dict) else item
        if path:
            paths.add(str(path))
    return paths


def pair_overlap(left: dict, right: dict) -> dict | None:
    """The overlap record for one ordered pair, or None when they do not match."""
    shared_paths = sorted(set(left.get("paths") or ()) & set(right.get("paths") or ()))
    if not shared_paths:
        return None
    left_tokens = intent_tokens(left.get("title") or "")
    right_tokens = intent_tokens(right.get("title") or "")
    shared_intent = sorted(left_tokens & right_tokens)
    if not shared_intent:
        return None
    similarity = intent_similarity(left_tokens, right_tokens)
    if len(shared_intent) < MIN_SHARED_INTENT and similarity < SINGLE_TOKEN_SIMILARITY:
        return None
    return {
        "shared_paths": shared_paths,
        "shared_intent": shared_intent,
        "intent_similarity": round(similarity, 2),
    }


def find_overlaps(entries: list[dict]) -> dict:
    """Map each PR number to the other open PRs whose fingerprint overlaps it.

    ``entries`` items carry ``number``, ``title``, ``url`` and ``paths``.
    Both directions are reported so either PR row is actionable on its own.
    """
    result = {entry["number"]: [] for entry in entries}
    for index, left in enumerate(entries):
        for right in entries[index + 1 :]:
            match = pair_overlap(left, right)
            if match is None:
                continue
            for this, other in ((left, right), (right, left)):
                result[this["number"]].append(
                    {
                        "number": other["number"],
                        "title": other.get("title") or "",
                        "url": other.get("url") or "",
                        **match,
                    }
                )
    for records in result.values():
        records.sort(key=lambda record: record["number"])
    return result


def find_pairs(entries: list[dict]) -> list[dict]:
    """One record per overlapping unordered pair, sorted by PR numbers.

    ``entries`` items carry ``number``, ``title``, ``url``, ``branch`` and
    ``paths``. The recommendation is deliberately simple and advisory: merge
    the lower-numbered PR (opened first) and retire the other.
    """
    pairs: list[dict] = []
    for index, left in enumerate(entries):
        for right in entries[index + 1 :]:
            match = pair_overlap(left, right)
            if match is None:
                continue
            by_number = {
                entry["number"]: entry for entry in (left, right) if entry.get("number") is not None
            }
            numbers = sorted(by_number)
            if len(numbers) != 2:
                continue
            merge, drop = numbers
            pairs.append(
                {
                    "prs": numbers,
                    "titles": [by_number[number].get("title") or "" for number in numbers],
                    "branches": [by_number[number].get("branch") or "" for number in numbers],
                    "urls": [by_number[number].get("url") or "" for number in numbers],
                    **match,
                    "merge": merge,
                    "drop": drop,
                    "recommendation": f"merge #{merge}, drop #{drop}",
                }
            )
    pairs.sort(key=lambda pair: pair["prs"])
    return pairs


def _warning_line(number: int, record: dict) -> str:
    return (
        f"PR #{number} and #{record['number']} overlap: "
        f"paths {', '.join(record['shared_paths'])}; "
        f"title intent {', '.join(record['shared_intent'])}"
    )


def pair_warnings(pairs: list[dict]) -> list[str]:
    """One advisory warning per pair returned by :func:`find_pairs`."""
    return [
        f"PR #{pair['prs'][0]} and #{pair['prs'][1]} overlap: "
        f"paths {', '.join(pair['shared_paths'])}; "
        f"title intent {', '.join(pair['shared_intent'])}"
        for pair in pairs
    ]


def warnings(overlap_map: dict) -> list[str]:
    """One advisory warning per overlapping pair (deduplicated)."""
    seen: set[tuple] = set()
    lines: list[str] = []
    for number, records in sorted(overlap_map.items()):
        for record in records:
            pair = tuple(sorted((number, record["number"])))
            if pair in seen:
                continue
            seen.add(pair)
            lines.append(_warning_line(number, record))
    return lines
