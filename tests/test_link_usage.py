from datetime import datetime

import aiosqlite
import pytest
import shortuuid

from .. import crud
from ..models import WithdrawLink


@pytest.mark.asyncio
async def test_link_usage_updates(monkeypatch):
    link = WithdrawLink(
        id="link", unique_hash="batch", usescsv="0,1", created_at=datetime.now()
    )
    first = shortuuid.uuid(name="linkbatch0")
    second = shortuuid.uuid(name="linkbatch1")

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

        assert await crud.remove_unique_withdraw_link(link, first)
        assert not await crud.remove_unique_withdraw_link(link, second)
        current = link.model_copy(update={"usescsv": "1"})
        assert await crud.remove_unique_withdraw_link(current, second)
        await crud.increment_withdraw_link(link)
        await crud.increment_withdraw_link(current)

        async with db.execute(
            "SELECT usescsv, used, open_time FROM withdraw.withdraw_link"
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None
        assert row[:2] == ("", 2)
        assert row[2] > 0
