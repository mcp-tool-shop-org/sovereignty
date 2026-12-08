#!/usr/bin/env python3
"""Atheris harness: share-code parser and game-id path-traversal boundary.

Properties:
* ``_parse_share_code(text)`` never raises on arbitrary Unicode strings and
  returns either a structured ``dict`` or an error ``str``;
* every valid ``_build_share_code(slug, tier, recipe, seed)`` round-trips
  losslessly with exact ``slug``, ``tier``, ``recipe``, and ``seed``;
* ``_validate_game_id(text)`` accepts ONLY canonical ``s<1..19 ASCII digits>``
  identifiers and rejects path traversal (``..``, ``/``, ``\\``), NUL/control
  characters, whitespace, and non-ASCII Unicode digits.

Run:
    ``python fuzz/fuzz_share_codes_and_ids.py -atheris_runs=100000 fuzz/corpus/share_codes_and_ids``
"""

from __future__ import annotations

import sys

from fuzz_common import Provider, instrument, main

with instrument(__name__ == "__main__"):
    from sov_cli.main import _build_share_code, _parse_share_code
    from sov_engine.io_utils import VALID_GAME_ID_PATTERN, _validate_game_id

_TIERS = ("campfire", "market-day", "town-hall", "treaty-table")
_RECIPES = ("cozy", "spicy", "market", "promise", "")


def check_share_codes_and_ids(data: bytes) -> None:
    p = Provider(data)
    mode = p.int_in_range(0, 2)

    if mode == 0:
        # Arbitrary input into _parse_share_code must never raise.
        raw = p.rest_text()
        parsed = _parse_share_code(raw)
        assert isinstance(parsed, (dict, str))
        if isinstance(parsed, dict):
            assert set(parsed.keys()) >= {"slug", "tier", "recipe", "seed"}
            assert str(parsed["seed"]).isdigit()

    elif mode == 1:
        # Round-trip property for built share codes.
        raw_slug = p.text(24).replace("|", "-") or "custom"
        tier = p.pick(_TIERS)
        recipe = p.pick(_RECIPES)
        seed = p.int_in_range(0, 999_999_999)

        code = _build_share_code(raw_slug, tier, recipe, seed)
        parsed = _parse_share_code(code)
        assert isinstance(parsed, dict), f"built share code failed to parse: {code!r} -> {parsed!r}"
        assert parsed["slug"] == raw_slug
        assert parsed["tier"] == tier
        assert parsed["recipe"] == recipe
        assert parsed["seed"] == str(seed)

    else:
        # Arbitrary input into _validate_game_id must enforce strict ASCII s<digits>.
        candidate = p.rest_text()
        try:
            _validate_game_id(candidate)
        except ValueError as exc:
            assert "s<digits>" in str(exc)
            assert VALID_GAME_ID_PATTERN.fullmatch(candidate) is None
        else:
            assert candidate.startswith("s")
            digits = candidate[1:]
            assert 1 <= len(digits) <= 19
            assert all("0" <= ch <= "9" for ch in digits), (
                f"non-ASCII digit accepted in game_id: {candidate!r}"
            )
            assert ".." not in candidate and "/" not in candidate and "\\" not in candidate


def TestOneInput(data: bytes) -> None:  # noqa: N802
    check_share_codes_and_ids(data)


if __name__ == "__main__":
    sys.exit(main(TestOneInput))
