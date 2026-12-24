"""
Tests for Nano (XNO) whale tracker.
"""

import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / 'src'))

from whale.nano import RAW_PER_XNO, NanoTracker, validate_nano_address


GENESIS = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"


def test_validate_nano_address():
    assert validate_nano_address(GENESIS) is True
    assert validate_nano_address("xrb_" + GENESIS[5:]) is True
    # Same address with its last character changed must be rejected
    assert validate_nano_address(GENESIS[:-1] + "1") is False
    assert validate_nano_address("nano_1") is False
    assert validate_nano_address("") is False


def test_raw_to_xno_conversion():
    # 1 XNO = 10^30 raw
    assert Decimal("1000000000000000000000000000000") / RAW_PER_XNO == Decimal("1")
    assert Decimal("1500000000000000000000000000000") / RAW_PER_XNO == Decimal("1.5")


@pytest.mark.asyncio
async def test_get_account_transactions_filters_confirmed_sends(monkeypatch):
    tracker = NanoTracker()
    tracker._xno_price = 1.0
    tracker.min_value_usd = 50000

    async def fake_rpc(action, **params):
        if action == "account_history":
            return {"history": [
                {"hash": "send_big", "type": "send"},
                {"hash": "send_small", "type": "send"},
                {"hash": "send_unconfirmed", "type": "send"},
                {"hash": "recv_one", "type": "receive"},
            ]}
        if action == "blocks_info":
            return {"blocks": {
                "send_big": {
                    "confirmed": "true",
                    "local_timestamp": "1700000000",
                    "subtype": "send",
                    "amount": "100000000000000000000000000000000000",  # 100000 XNO
                    "contents": {"link_as_account": "nano_1111111111111111111111111111111111111111111111111111hifc8npp"},
                },
                "send_unconfirmed": {
                    "confirmed": "false",
                    "subtype": "send",
                    "amount": "200000000000000000000000000000000000",  # 200000 XNO
                    "contents": {"link_as_account": "nano_1111111111111111111111111111111111111111111111111111hifc8npp"},
                },
                "send_small": {
                    "confirmed": "true",
                    "subtype": "send",
                    "amount": "1000000000000000000000000000000",  # 1 XNO
                    "contents": {"link_as_account": "nano_1111111111111111111111111111111111111111111111111111hifc8npp"},
                },
            }}
        return {}

    monkeypatch.setattr(tracker, "_rpc", fake_rpc)

    txs = await tracker.get_account_transactions(GENESIS, limit=10)

    assert len(txs) == 1
    assert txs[0].tx_hash == "send_big"
    assert txs[0].amount_xno == Decimal("100000")
    assert txs[0].confirmed is True
    assert txs[0].timestamp.timestamp() == 1700000000


@pytest.mark.asyncio
async def test_old_send_without_node_time_is_skipped(monkeypatch):
    """node.somenano.com answers local_timestamp "0" for blocks older than its own records.

    The undated block is recorded from blocks_info on 2026-12-24 (Natrium donation account,
    height 46, a 2018 send). It must not be reported (or saved) as a transfer happening now,
    while a dated send next to it is still kept.
    """
    tracker = NanoTracker()
    tracker._xno_price = 1.0
    tracker.min_value_usd = 50
    old_send = "34F8FCC005AF5A183EE814DC8A7D8972DC32313B5A379946714783E99C91761E"
    new_send = "B" * 64
    target = "nano_3xemzomy4atzmq5u55mzzixqw9zxykyeyeiqia7rb1xy1saufpr8wzder1xh"

    async def fake_rpc(action, **params):
        if action == "account_history":
            return {"history": [{"hash": new_send, "type": "send"}, {"hash": old_send, "type": "send"}]}
        if action == "blocks_info":
            return {"blocks": {
                old_send: {
                    "block_account": "nano_1natrium1o3z5519ifou7xii8crpxpk8y65qmkih8e8bpsjri651oza8imdd",
                    "amount": "100644000000000000000000000000000",  # 100.644 XNO
                    "height": "46",
                    "local_timestamp": "0",
                    "confirmed": "true",
                    "subtype": "send",
                    "contents": {"link_as_account": target},
                },
                new_send: {
                    "amount": "100644000000000000000000000000000",
                    "local_timestamp": "1797660686",
                    "confirmed": "true",
                    "subtype": "send",
                    "contents": {"link_as_account": target},
                },
            }}
        return {}

    monkeypatch.setattr(tracker, "_rpc", fake_rpc)

    txs = await tracker.get_account_transactions(GENESIS, limit=10)

    assert [tx.tx_hash for tx in txs] == [new_send]
    assert txs[0].amount_xno == Decimal("100.644")
    assert txs[0].timestamp.timestamp() == 1797660686
