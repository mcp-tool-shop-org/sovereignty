"""Regression tests for Wave GG7 daemon performance & wire-shape improvements.

Covers:
  - [0b26fbb0] Async non-blocking round verification + per-txid memo cache +
    single-RPC reset verdicts (16-round batched game across 2 txids = 2 RPCs).
  - [7139e74b] GameSummary ``game_over`` in ``GET /games`` + compact
    ``GET /games/{id}?view=summary`` projection without unbounded logs.
  - [f009b7b3] Inline ``anchor_status`` + ``txid`` on ``GET /games/{id}/proofs``
    computed from a single pending/anchor index read per request.

All XRPL calls are strictly mocked offline — zero live sockets or daemons.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

httpx = pytest.importorskip("httpx", reason="daemon extra not installed")
pytest.importorskip("starlette", reason="daemon extra not installed")

_FIXED_TOKEN = "test-token-gg7-perf"
_AUTH = {"Authorization": f"Bearer {_FIXED_TOKEN}"}


def _build_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from sov_daemon.server import DaemonConfig, build_app

    monkeypatch.chdir(tmp_path)
    return build_app(DaemonConfig(network="testnet", readonly=True, token=_FIXED_TOKEN))


def _seed_batched_game(root: Path, game_id: str = "s101", rounds: int = 16) -> list[str]:
    game_dir = root / ".sov" / "games" / game_id
    proofs_dir = game_dir / "proofs"
    proofs_dir.mkdir(parents=True, exist_ok=True)
    state_doc = {
        "schema_version": 1,
        "config": {
            "seed": 42,
            "ruleset": "campfire_v1",
            "max_players": 2,
            "max_rounds": rounds,
            "board_size": 16,
        },
        "players": [
            {
                "name": "Alice",
                "coins": 12,
                "reputation": 7,
                "upgrades": 2,
                "vouchers_held": [{"id": "v1", "issuer": "Bob", "terms": "verbose" * 50}],
                "active_deals": [{"id": "d1", "payload": "verbose" * 50}],
                "active_treaties": [{"id": "t1", "clauses": ["x"] * 50}],
                "resources": {"food": 3},
                "internal_notes": "unused" * 200,
            }
        ],
        "current_round": rounds,
        "game_over": False,
        "winner": None,
        "turn_log": [{"round": i, "events": ["x" * 200]} for i in range(1, 100)],
    }
    (game_dir / "state.json").write_text(json.dumps(state_doc), encoding="utf-8")
    hashes: list[str] = []
    numbered = min(rounds, 15)
    for r in range(1, numbered + 1):
        digest = f"{r:064x}"
        hashes.append(digest)
        (proofs_dir / f"round_{r:03d}.proof.json").write_text(
            json.dumps(
                {
                    "proof_version": 2,
                    "game_id": game_id,
                    "round": r,
                    "envelope_hash": digest,
                    "timestamp_utc": "2026-05-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
    if rounds > 15:
        digest = f"{16:064x}"
        hashes.append(digest)
        (proofs_dir / "round_final.proof.json").write_text(
            json.dumps(
                {
                    "proof_version": 2,
                    "game_id": game_id,
                    "round": "FINAL",
                    "final": True,
                    "envelope_hash": digest,
                    "timestamp_utc": "2026-05-01T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
    (game_dir / "pending-anchors.json").write_text(
        json.dumps({"schema_version": 1, "entries": {}}),
        encoding="utf-8",
    )
    return hashes


class _FakeAsyncTransport:
    def __init__(
        self,
        responses: dict[str, tuple[bool | None, list[str]]],
        delay: float = 0.0,
    ) -> None:
        self.responses = responses
        self.delay = delay
        self.calls: list[str] = []

    async def fetch_tx_memos(self, txid: str) -> tuple[bool | None, list[str]]:
        self.calls.append(txid)
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        return self.responses.get(txid, (False, []))


async def test_default_verify_transport_is_async() -> None:
    from sov_daemon.server import get_verify_transport
    from sov_transport.xrpl_async import AsyncXRPLTransport

    transport = get_verify_transport("testnet")
    assert isinstance(transport, AsyncXRPLTransport)


async def test_verify_16_batched_rounds_uses_2_async_rpcs_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sov_engine.proof import record_anchors

    app = _build_app(tmp_path, monkeypatch)
    hashes = _seed_batched_game(tmp_path, "s101", rounds=16)

    tx1 = "TX_BATCH_1"
    tx2 = "TX_BATCH_2"
    round_keys = [str(i) for i in range(1, 16)] + ["FINAL"]
    mapping = {rk: (tx1 if idx < 8 else tx2) for idx, rk in enumerate(round_keys)}
    record_anchors("s101", mapping)

    fake = _FakeAsyncTransport(
        {
            tx1: (True, [f"sov|r={round_keys[i]}|sha256:{hashes[i]}" for i in range(8)]),
            tx2: (True, [f"sov|r={round_keys[i]}|sha256:{hashes[i]}" for i in range(8, 16)]),
        }
    )
    monkeypatch.setattr("sov_daemon.server.get_verify_transport", lambda network: fake)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for rk in round_keys:
            resp = await client.get(f"/games/s101/verify/{rk}", headers=_AUTH)
            assert resp.status_code == 200
            body = resp.json()
            assert body["anchor_status"] == "anchored"
            assert body["chain_lookup"] == "found"

    # 16 rounds (1..15 + FINAL) across 2 batched transactions -> exactly 2 async RPCs total.
    assert fake.calls == [tx1, tx2]


async def test_verify_reset_uses_single_rpc_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sov_engine.proof import record_anchors

    monkeypatch.setattr(
        "sov_transport.resets._now",
        lambda: datetime(2026, 12, 1, tzinfo=UTC),
    )
    app = _build_app(tmp_path, monkeypatch)
    _seed_batched_game(tmp_path, "s102", rounds=4)
    record_anchors("s102", {"1": "TX_GONE", "2": "TX_GONE"})

    fake = _FakeAsyncTransport({"TX_GONE": (False, [])})
    monkeypatch.setattr("sov_daemon.server.get_verify_transport", lambda network: fake)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.get("/games/s102/verify/1", headers=_AUTH)
        r2 = await client.get("/games/s102/verify/2", headers=_AUTH)

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.json()["chain_lookup"] == "reset"
    assert r2.json()["chain_lookup"] == "reset"
    assert r1.json()["reset_signal"] == "announced"
    # Single RPC total across both rounds (no duplicate tx_exists reset probe).
    assert fake.calls == ["TX_GONE"]


async def test_verify_does_not_block_concurrent_health_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sov_engine.proof import record_anchors

    app = _build_app(tmp_path, monkeypatch)
    hashes = _seed_batched_game(tmp_path, "s103", rounds=1)
    record_anchors("s103", {"1": "TX_SLOW"})

    entered = threading.Event()
    release = threading.Event()

    class _BlockingSyncTransport:
        def is_anchored_on_chain(self, txid: str, expected_hash: str) -> str:
            entered.set()
            assert release.wait(timeout=5.0)
            assert txid == "TX_SLOW"
            assert expected_hash == hashes[0]
            return "found"

    monkeypatch.setattr(
        "sov_daemon.server.get_verify_transport", lambda network: _BlockingSyncTransport()
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        verify_task = asyncio.create_task(client.get("/games/s103/verify/1", headers=_AUTH))
        while not entered.is_set():
            await asyncio.sleep(0.005)
        # /health must finish BEFORE release.set() unblocks the worker thread.
        health = await client.get("/health", headers=_AUTH)
        assert not verify_task.done()
        release.set()
        verify_resp = await verify_task

    assert health.status_code == 200
    assert verify_resp.status_code == 200
    assert verify_resp.json()["chain_lookup"] == "found"


async def test_games_emits_game_over_and_summary_view_omits_turn_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _build_app(tmp_path, monkeypatch)
    _seed_batched_game(tmp_path, "s104", rounds=2)

    finished_dir = tmp_path / ".sov" / "games" / "s105"
    finished_dir.mkdir(parents=True, exist_ok=True)
    (finished_dir / "state.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "config": {
                    "seed": 7,
                    "ruleset": "campfire_v1",
                    "max_players": 2,
                    "max_rounds": 10,
                    "board_size": 16,
                },
                "players": [{"name": "Alice", "coins": 5, "reputation": 3, "upgrades": 0}],
                "current_round": 10,
                "game_over": True,
                "winner": "Alice",
            }
        ),
        encoding="utf-8",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        games_resp = await client.get("/games", headers=_AUTH)
        assert games_resp.status_code == 200
        by_id = {g["game_id"]: g for g in games_resp.json()}
        assert by_id["s104"]["game_over"] is False
        assert by_id["s105"]["game_over"] is True

        full_resp = await client.get("/games/s104", headers=_AUTH)
        summary_resp = await client.get("/games/s104?view=summary", headers=_AUTH)

    assert full_resp.status_code == 200
    assert summary_resp.status_code == 200
    assert "turn_log" in full_resp.json()
    summary = summary_resp.json()
    assert "turn_log" not in summary
    assert len(summary_resp.content) < len(full_resp.content) // 4
    assert summary["current_round"] == 2
    assert summary["game_over"] is False
    assert summary["players"][0]["name"] == "Alice"
    assert summary["players"][0]["vouchers_held"] == [{"id": "v1"}]
    assert "internal_notes" not in summary["players"][0]


async def test_proofs_list_embeds_anchor_status_with_single_index_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sov_daemon.server as srv
    from sov_engine.io_utils import add_pending_anchor
    from sov_engine.proof import record_anchors

    app = _build_app(tmp_path, monkeypatch)
    hashes = _seed_batched_game(tmp_path, "s106", rounds=3)
    record_anchors("s106", {"1": "TX_R1"})
    add_pending_anchor("s106", "2", hashes[1])

    orig_heal = srv._heal_stale_pending_against_anchors
    heal_calls = 0

    def _counting_heal(game_id: str) -> tuple[dict[str, Any], dict[str, str]]:
        nonlocal heal_calls
        heal_calls += 1
        return orig_heal(game_id)

    monkeypatch.setattr(srv, "_heal_stale_pending_against_anchors", _counting_heal)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/games/s106/proofs", headers=_AUTH)

    assert resp.status_code == 200
    items = resp.json()
    assert len(items) == 3
    by_round = {str(item["round"]): item for item in items}
    assert by_round["1"]["anchor_status"] == "anchored"
    assert by_round["1"]["txid"] == "TX_R1"
    assert by_round["2"]["anchor_status"] == "pending"
    assert "txid" not in by_round["2"]
    assert by_round["3"]["anchor_status"] == "missing"
    # Read pending + anchors index exactly once for all 3 rounds.
    assert heal_calls == 1


async def test_async_transport_fetch_tx_memos_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    from sov_transport.xrpl_async import AsyncXRPLTransport
    from sov_transport.xrpl_internals import XRPLNetwork

    memo_hex = f"sov|sha256:{'a' * 64}".encode().hex().upper()

    class _FakeResp:
        def __init__(self, ok: bool, result: dict[str, Any]) -> None:
            self._ok = ok
            self.result = result

        def is_successful(self) -> bool:
            return self._ok

    responses: dict[str, Any] = {
        "TX_OK": _FakeResp(True, {"Memos": [{"Memo": {"MemoData": memo_hex}}]}),
        "TX_NOT_FOUND": _FakeResp(False, {"error": "txnNotFound"}),
        "TX_RPC_ERR": _FakeResp(False, {"error": "rippledBusy"}),
    }

    class _FakeClient:
        def __init__(self, url: str) -> None:
            self.url = url

        async def request(self, req: Any) -> Any:
            tx = req.transaction
            if tx == "TX_NET_ERR":
                raise ConnectionError("offline")
            return responses[tx]

        async def aclose(self) -> None:
            return None

    class _FakeTx:
        def __init__(self, transaction: str) -> None:
            self.transaction = transaction

    xrpl_mod = types.ModuleType("xrpl")
    xrpl_asyncio = types.ModuleType("xrpl.asyncio")
    xrpl_clients = types.ModuleType("xrpl.asyncio.clients")
    xrpl_models = types.ModuleType("xrpl.models")
    xrpl_clients.AsyncJsonRpcClient = _FakeClient  # type: ignore[attr-defined]
    xrpl_models.Tx = _FakeTx  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "xrpl", xrpl_mod)
    monkeypatch.setitem(sys.modules, "xrpl.asyncio", xrpl_asyncio)
    monkeypatch.setitem(sys.modules, "xrpl.asyncio.clients", xrpl_clients)
    monkeypatch.setitem(sys.modules, "xrpl.models", xrpl_models)

    t = AsyncXRPLTransport(network=XRPLNetwork.TESTNET)
    assert await t.fetch_tx_memos("TX_OK") == (True, [f"sov|sha256:{'a' * 64}"])
    assert await t.fetch_tx_memos("TX_NOT_FOUND") == (False, [])
    assert await t.fetch_tx_memos("TX_RPC_ERR") == (None, [])
    assert await t.fetch_tx_memos("TX_NET_ERR") == (None, [])
    assert await t.tx_exists("TX_OK") is True
    assert await t.tx_exists("TX_NOT_FOUND") is False


async def test_async_transport_fetch_tx_memos_defensive_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sov_transport.xrpl_async import AsyncXRPLTransport
    from sov_transport.xrpl_internals import XRPLNetwork

    t = AsyncXRPLTransport(network=XRPLNetwork.TESTNET)
    with pytest.raises(ValueError, match="txid must be non-empty"):
        await t.fetch_tx_memos("")

    memo_hex = f"sov|sha256:{'c' * 64}".encode().hex().upper()

    class _ExplodingOkResp:
        result: dict[str, Any] = {}

        def is_successful(self) -> bool:
            raise RuntimeError("bad status")

    class _MixedMemosResp:
        result: dict[str, Any] = {
            "Memos": [
                "not-a-dict",
                {"Memo": "not-a-dict"},
                {"Memo": {"MemoData": memo_hex}},
            ]
        }

        def is_successful(self) -> bool:
            return True

    class _FakeClient:
        def __init__(self, url: str) -> None:
            self.url = url

        async def request(self, req: Any) -> Any:
            if req.transaction == "TX_BOOM_OK":
                return _ExplodingOkResp()
            return _MixedMemosResp()

        async def aclose(self) -> None:
            return None

    class _FakeTx:
        def __init__(self, transaction: str) -> None:
            self.transaction = transaction

    xrpl_mod = types.ModuleType("xrpl")
    xrpl_asyncio = types.ModuleType("xrpl.asyncio")
    xrpl_clients = types.ModuleType("xrpl.asyncio.clients")
    xrpl_models = types.ModuleType("xrpl.models")
    xrpl_clients.AsyncJsonRpcClient = _FakeClient  # type: ignore[attr-defined]
    xrpl_models.Tx = _FakeTx  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "xrpl", xrpl_mod)
    monkeypatch.setitem(sys.modules, "xrpl.asyncio", xrpl_asyncio)
    monkeypatch.setitem(sys.modules, "xrpl.asyncio.clients", xrpl_clients)
    monkeypatch.setitem(sys.modules, "xrpl.models", xrpl_models)

    assert await t.fetch_tx_memos("TX_BOOM_OK") == (None, [])
    assert await t.fetch_tx_memos("TX_MIXED") == (True, [f"sov|sha256:{'c' * 64}"])

    monkeypatch.setitem(sys.modules, "xrpl.asyncio.clients", None)
    with pytest.raises(RuntimeError, match="xrpl-py is not installed"):
        await t.fetch_tx_memos("TX_ANY")


def test_project_game_summary_defensive_branches() -> None:
    from sov_daemon.server import _compact_id_items, _project_game_summary

    assert _compact_id_items("not-a-list") == []
    assert _compact_id_items(["raw", {"other": 1}, {"id": "v1"}]) == [
        {"id": 0},
        {"id": 1},
        {"id": "v1"},
    ]

    summary = _project_game_summary(
        {
            "config": {},
            "players": [
                "skip-non-dict",
                {
                    "name": "Alice",
                    "vouchers_held": "bad",
                    "active_deals": ["d-raw"],
                    "active_treaties": None,
                    "resources": "bad",
                },
            ],
        }
    )
    assert len(summary["players"]) == 1
    assert summary["players"][0]["vouchers_held"] == []
    assert summary["players"][0]["active_deals"] == [{"id": 0}]
    assert summary["players"][0]["active_treaties"] == []
    assert summary["players"][0]["resources"] == {}


async def test_verify_round_edge_branches_async_and_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sov_engine.proof import record_anchors

    app = _build_app(tmp_path, monkeypatch)
    _seed_batched_game(tmp_path, "s107", rounds=4)
    record_anchors(
        "s107",
        {
            "1": "TX_INDET",
            "2": "TX_WRONG_HASH",
            "3": "TX_NO_RESET",
            "4": "TX_LEGACY",
        },
    )

    monkeypatch.setattr(
        "sov_transport.resets._now",
        lambda: datetime(2026, 4, 1, tzinfo=UTC),
    )
    fake_async = _FakeAsyncTransport(
        {
            "TX_INDET": (None, []),
            "TX_WRONG_HASH": (True, ["sov|sha256:" + "f" * 64]),
            "TX_NO_RESET": (False, []),
        }
    )
    monkeypatch.setattr("sov_daemon.server.get_verify_transport", lambda network: fake_async)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.get("/games/s107/verify/1", headers=_AUTH)
        r2 = await client.get("/games/s107/verify/2", headers=_AUTH)
        r3 = await client.get("/games/s107/verify/3", headers=_AUTH)

    assert r1.json()["chain_lookup"] == "lookup_failed"
    assert r2.json()["chain_lookup"] == "not_found"
    assert r3.json()["chain_lookup"] == "not_found"

    class _AsyncLegacyTransport:
        def __init__(self, verdict: str, exists: bool | None) -> None:
            self._verdict = verdict
            self._exists = exists

        async def is_anchored_on_chain(self, txid: str, expected_hash: str) -> str:
            return self._verdict

        async def tx_exists(self, txid: str) -> bool | None:
            return self._exists

    class _SyncLegacyTransport:
        def is_anchored_on_chain(self, txid: str, expected_hash: str) -> str:
            return "not_found"

        def tx_exists(self, txid: str) -> bool | None:
            return False

    monkeypatch.setattr(
        "sov_transport.resets._now",
        lambda: datetime(2026, 12, 1, tzinfo=UTC),
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        monkeypatch.setattr(
            "sov_daemon.server.get_verify_transport",
            lambda network: _AsyncLegacyTransport("found", True),
        )
        r_found = await client.get("/games/s107/verify/4", headers=_AUTH)
        assert r_found.json()["chain_lookup"] == "found"

        monkeypatch.setattr(
            "sov_daemon.server.get_verify_transport",
            lambda network: _AsyncLegacyTransport("not_found", False),
        )
        r_reset = await client.get("/games/s107/verify/4", headers=_AUTH)
        assert r_reset.json()["chain_lookup"] == "reset"

        monkeypatch.setattr(
            "sov_daemon.server.get_verify_transport",
            lambda network: _AsyncLegacyTransport("not_found", True),
        )
        r_nf = await client.get("/games/s107/verify/4", headers=_AUTH)
        assert r_nf.json()["chain_lookup"] == "not_found"

        monkeypatch.setattr(
            "sov_daemon.server.get_verify_transport",
            lambda network: _AsyncLegacyTransport("unexpected", True),
        )
        r_unk = await client.get("/games/s107/verify/4", headers=_AUTH)
        assert r_unk.json()["chain_lookup"] == "lookup_failed"

        monkeypatch.setattr(
            "sov_daemon.server.get_verify_transport",
            lambda network: _SyncLegacyTransport(),
        )
        r_sync_reset = await client.get("/games/s107/verify/4", headers=_AUTH)
        assert r_sync_reset.json()["chain_lookup"] == "reset"
