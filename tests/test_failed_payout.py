from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
import shortuuid
from lnbits.exceptions import PaymentError
from lnurl import LnurlErrorResponse

from .. import crud
from .. import views_lnurl as views
from ..models import WithdrawLink


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "usescsv"),
    [
        # the payment failed: the voucher can be used again
        (PaymentError("Payment failed: no route", status="failed"), ["0", "1"]),
        # unknown outcome: the voucher stays used
        (Exception("connection reset"), ["1"]),
    ],
)
async def test_failed_payout_keeps_unique_voucher(monkeypatch, error, usescsv):
    link = WithdrawLink(
        id="link",
        wallet="wallet",
        unique_hash="batch",
        k1="k1",
        uses=2,
        is_unique=True,
        usescsv="0,1",
        created_at=datetime.now(),
    )
    voucher = shortuuid.uuid(name="linkbatch0")

    async with aiosqlite.connect(":memory:") as db:
        monkeypatch.setattr(crud, "db", db)
        await db.execute("ATTACH DATABASE ':memory:' AS withdraw")
        await db.execute(
            "CREATE TABLE withdraw.withdraw_link "
            "(id TEXT PRIMARY KEY, usescsv TEXT, used INTEGER, open_time INTEGER)"
        )
        await db.execute(
            "INSERT INTO withdraw.withdraw_link VALUES (:id, :usescsv, 0, 0)",
            {"id": link.id, "usescsv": link.usescsv},
        )

        monkeypatch.setattr(
            views, "get_withdraw_link_by_hash", AsyncMock(return_value=link)
        )
        monkeypatch.setattr(
            views, "decode_bolt11", lambda pr: SimpleNamespace(amount_msat=10_000)
        )
        monkeypatch.setattr(
            views, "min_max_withdrawable", AsyncMock(return_value=(1, 10))
        )
        monkeypatch.setattr(views, "create_hash_check", AsyncMock())
        monkeypatch.setattr(views, "delete_hash_check", AsyncMock())
        monkeypatch.setattr(views, "pay_invoice", AsyncMock(side_effect=error))

        response = await views.api_lnurl_callback(
            unique_hash="batch", k1="k1", pr="lnbc", id_unique_hash=voucher
        )
        assert isinstance(response, LnurlErrorResponse)

        async with db.execute(
            "SELECT usescsv, used FROM withdraw.withdraw_link"
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None
        assert sorted(row[0].split(",")) == usescsv
        assert row[1] == 0
