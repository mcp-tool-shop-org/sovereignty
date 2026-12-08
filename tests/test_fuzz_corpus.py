"""Deterministic corpus and pseudo-random driver for ``fuzz/`` Atheris harnesses.

Exercises every ``check_*`` function under ``fuzz/`` across:
1. every committed seed file in ``fuzz/corpus/<target>/``;
2. fixed-seed deterministic pseudo-random byte streams (reproducible in CI on
   every platform without requiring Atheris's Linux-only wheels);
3. targeted regression cases for the parser/boundary bugs fixed alongside the
   harnesses (non-UTF-8 proof/anchor bytes, non-object JSON in ``verify_proof``,
   non-ASCII Unicode digits in ``_validate_game_id``).
"""

from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FUZZ_DIR = ROOT / "fuzz"
if str(FUZZ_DIR) not in sys.path:
    sys.path.insert(0, str(FUZZ_DIR))

from fuzz_auth_and_schemas import check_auth_and_schemas  # noqa: E402
from fuzz_proof_and_hashing import check_proof_and_hashing  # noqa: E402
from fuzz_share_codes_and_ids import check_share_codes_and_ids  # noqa: E402

from sov_cli.errors import ProofFormatError  # noqa: E402
from sov_engine.hashing import verify_proof  # noqa: E402
from sov_engine.io_utils import _validate_game_id, anchors_file  # noqa: E402
from sov_engine.proof import _read_anchors, read_anchors_file, verify_proof_local  # noqa: E402

_CORPUS_ROOT = FUZZ_DIR / "corpus"


def _corpus_files(subdir: str) -> list[Path]:
    folder = _CORPUS_ROOT / subdir
    files = sorted(p for p in folder.iterdir() if p.is_file())
    assert files, f"expected seed files under {folder}"
    return files


def _random_stream(seed: int, count: int, max_len: int = 160) -> list[bytes]:
    rng = random.Random(seed)
    return [rng.randbytes(rng.randint(0, max_len)) for _ in range(count)]


def test_fuzz_proof_and_hashing_corpus_and_random(tmp_path: Path) -> None:
    for seed_file in _corpus_files("proof_and_hashing"):
        raw = seed_file.read_bytes()
        for mode in (b"\x00", b"\x01", b"\x02"):
            check_proof_and_hashing(mode + raw, work_dir=tmp_path)

    for sample in _random_stream(seed=0x5073_0001, count=150):
        check_proof_and_hashing(sample, work_dir=tmp_path)


def test_fuzz_share_codes_and_ids_corpus_and_random() -> None:
    for seed_file in _corpus_files("share_codes_and_ids"):
        raw = seed_file.read_bytes()
        for mode in (b"\x00", b"\x01", b"\x02"):
            check_share_codes_and_ids(mode + raw)

    for sample in _random_stream(seed=0x5073_0002, count=200):
        check_share_codes_and_ids(sample)


def test_fuzz_auth_and_schemas_corpus_and_random(tmp_path: Path) -> None:
    for seed_file in _corpus_files("auth_and_schemas"):
        raw = seed_file.read_bytes()
        for mode in (b"\x00", b"\x01", b"\x02"):
            check_auth_and_schemas(mode + raw, work_dir=tmp_path)

    for sample in _random_stream(seed=0x5073_0003, count=150):
        check_auth_and_schemas(sample, work_dir=tmp_path)


def test_proof_and_anchor_readers_reject_invalid_utf8_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Non-UTF-8 bytes must raise ProofFormatError or degrade cleanly, never UnicodeDecodeError."""
    bad_proof = tmp_path / "corrupt.proof.json"
    bad_proof.write_bytes(b"\xff\xfe\x80not-utf8")

    with pytest.raises(ProofFormatError):
        verify_proof(bad_proof)
    with pytest.raises(ProofFormatError):
        verify_proof_local(bad_proof)

    non_obj_proof = tmp_path / "list.proof.json"
    non_obj_proof.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ProofFormatError):
        verify_proof(non_obj_proof)

    bad_anchors = tmp_path / "anchors.json"
    bad_anchors.write_bytes(b"\xff\xfe\x80not-utf8")
    assert read_anchors_file(bad_anchors) == {}

    monkeypatch.chdir(tmp_path)
    game_anchors = anchors_file("s42")
    game_anchors.parent.mkdir(parents=True, exist_ok=True)
    game_anchors.write_bytes(b"\xff\xfe\x80not-utf8")
    assert _read_anchors("s42") == {}


@pytest.mark.parametrize(
    "bad_id",
    [
        "s\u0661",  # Arabic-Indic digit 1
        "s\uff14\uff12",  # Fullwidth digits 42
        "s\u0967",  # Devanagari digit 1
        "../s42",
        "s42/../../etc",
        "s42\x00",
        "s" + "9" * 20,
    ],
)
def test_validate_game_id_rejects_unicode_digits_and_traversal(bad_id: str) -> None:
    with pytest.raises(ValueError, match="invalid game_id"):
        _validate_game_id(bad_id)
