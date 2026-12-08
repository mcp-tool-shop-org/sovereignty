#!/usr/bin/env python3
"""Atheris harness: v2 round proofs, canonical JSON, hashing, and anchors.

Properties:
* ``canonical_json`` is deterministic, LF-only, and invariant to dict insertion order;
* ``_compute_envelope_hash`` in ``sov_engine.hashing`` and ``sov_engine.proof``
  always agree and emit a 64-char lowercase SHA-256 hex digest;
* tampering any field in a valid v2 proof envelope forces ``verify_proof_local``
  and ``verify_proof`` to report a mismatch (never silently valid);
* ``verify_proof``, ``verify_proof_local``, and ``read_anchors_file`` never
  crash with unhandled exceptions on arbitrary/malformed/non-UTF-8 bytes.

Run: ``python fuzz/fuzz_proof_and_hashing.py -atheris_runs=100000 fuzz/corpus/proof_and_hashing``
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from fuzz_common import Provider, instrument, main

with instrument(__name__ == "__main__"):
    from sov_cli.errors import ProofFormatError
    from sov_engine.hashing import (
        PROOF_VERSION,
        verify_proof,
    )
    from sov_engine.hashing import (
        _compute_envelope_hash as hashing_envelope_hash,
    )
    from sov_engine.proof import (
        _compute_envelope_hash as proof_envelope_hash,
    )
    from sov_engine.proof import (
        read_anchors_file,
        verify_proof_local,
    )
    from sov_engine.serialize import canonical_json


def _build_envelope(p: Provider) -> dict[str, Any]:
    seed = p.int_in_range(0, 10_000_000)
    round_num = p.int_in_range(1, 30)
    players = [p.text(16) or f"P{i}" for i in range(p.int_in_range(1, 4))]
    envelope: dict[str, Any] = {
        "game_id": f"s{seed}",
        "players": players,
        "proof_version": PROOF_VERSION,
        "rng_seed": seed,
        "round": round_num,
        "ruleset": p.pick(("campfire_v1", "market_day_v1", "town_hall_v1", "treaty_table_v1")),
        "state": {
            "coins": p.int_in_range(0, 100),
            "note": p.text(32),
            "schema_version": 1,
        },
        "timestamp_utc": "2026-12-07T00:00:00Z",
    }
    if p.bool():
        envelope["final"] = True
    return envelope


def _run_checks(data: bytes, work_dir: Path) -> None:
    p = Provider(data)
    mode = p.int_in_range(0, 2)

    if mode == 0:
        # Mode 0: valid v2 proof canonicalization, hash agreement, and tamper detection
        env = _build_envelope(p)
        rev_env = dict(reversed(list(env.items())))

        c1 = canonical_json(env)
        c2 = canonical_json(rev_env)
        assert c1 == c2, "canonical_json must be invariant to key insertion order"
        assert "\r" not in c1, "canonical_json must emit LF-only line endings"

        h1 = hashing_envelope_hash(env)
        h2 = proof_envelope_hash(rev_env)
        assert h1 == h2, "hashing and proof modules diverged on envelope_hash"
        assert len(h1) == 64
        int(h1, 16)

        env["envelope_hash"] = h1
        proof_path = work_dir / "valid.proof.json"
        proof_path.write_text(canonical_json(env), encoding="utf-8", newline="\n")

        assert verify_proof_local(proof_path) is True
        ok, _ = verify_proof(proof_path)
        assert ok is True

        # Tamper a field and assert verification catches it.
        tampered = dict(env)
        tampered["round"] = int(env["round"]) + 1
        tampered_path = work_dir / "tampered.proof.json"
        tampered_path.write_text(canonical_json(tampered), encoding="utf-8", newline="\n")

        assert verify_proof_local(tampered_path) is False
        ok_t, _ = verify_proof(tampered_path)
        assert ok_t is False

    elif mode == 1:
        # Mode 1: arbitrary raw bytes fed into proof readers (must never crash unexpectedly)
        raw = p.rest()
        proof_path = work_dir / "raw.proof.json"
        proof_path.write_bytes(raw)

        try:
            res = verify_proof_local(proof_path)
            assert isinstance(res, bool)
        except ProofFormatError:
            pass

        try:
            ok, msg = verify_proof(proof_path)
            assert isinstance(ok, bool)
            assert isinstance(msg, str)
        except ProofFormatError:
            pass

    else:
        # Mode 2: arbitrary bytes or structured JSON fed into read_anchors_file
        anchors_path = work_dir / "anchors.json"
        if p.bool():
            anchors_path.write_bytes(p.rest())
        else:
            doc: dict[str, Any] = {
                "schema_version": p.pick((1, 2, None, "bad")),
                "entries": {p.text(8): p.text(16)},
            }
            anchors_path.write_text(json.dumps(doc), encoding="utf-8")

        result = read_anchors_file(anchors_path)
        assert isinstance(result, dict)
        for k, v in result.items():
            assert isinstance(k, str)
            assert isinstance(v, str)


def check_proof_and_hashing(data: bytes, *, work_dir: Path | None = None) -> None:
    if work_dir is not None:
        _run_checks(data, work_dir)
        return
    with tempfile.TemporaryDirectory() as tmp:
        _run_checks(data, Path(tmp))


def TestOneInput(data: bytes) -> None:  # noqa: N802
    check_proof_and_hashing(data)


if __name__ == "__main__":
    sys.exit(main(TestOneInput))
