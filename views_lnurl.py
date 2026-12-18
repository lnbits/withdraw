import json
from datetime import datetime

import httpx
import shortuuid
from bolt11 import decode as decode_bolt11
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from lnbits.core.crud import update_payment
from lnbits.core.models import Payment
from lnbits.core.services import pay_invoice
from lnbits.exceptions import PaymentError
from lnbits.settings import settings
from lnbits.utils.safe_http import SafeHttpClient
from lnurl import (
    CallbackUrl,
    LnurlErrorResponse,
    LnurlSuccessResponse,
    LnurlWithdrawResponse,
    MilliSatoshi,
)
from loguru import logger
from pydantic import TypeAdapter

from .crud import (
    create_hash_check,
    delete_hash_check,
    get_withdraw_link_by_hash,
    increment_withdraw_link,
    remove_unique_withdraw_link,
    restore_unique_withdraw_link,
)
from .helpers import min_max_withdrawable
from .models import WithdrawLink

withdraw_ext_lnurl = APIRouter(prefix="/api/v1/lnurl")


@withdraw_ext_lnurl.get(
    "/{unique_hash}",
    response_class=JSONResponse,
    name="withdraw.api_lnurl_response",
    openapi_extra={"x-lnbits-local-lnurl": True},
)
async def api_lnurl_response(
    request: Request, unique_hash: str
) -> LnurlWithdrawResponse | LnurlErrorResponse:
    link = await get_withdraw_link_by_hash(unique_hash)

    if not link:
        return LnurlErrorResponse(reason="Withdraw link does not exist.")

    if not link.enabled:
        return LnurlErrorResponse(reason="Withdraw link is disabled.")

    if link.is_expired:
        return LnurlErrorResponse(reason="Withdraw link has expired.")

    if link.is_spent:
        return LnurlErrorResponse(reason="Withdraw is spent.")

    if link.is_unique:
        return LnurlErrorResponse(reason="This link requires an id_unique_hash.")

    url = str(
        request.url_for("withdraw.api_lnurl_callback", unique_hash=link.unique_hash)
    )

    min_withdrawable, max_withdrawable = await min_max_withdrawable(link)

    callback_url = TypeAdapter(CallbackUrl).validate_python(url)
    return LnurlWithdrawResponse(
        callback=callback_url,
        k1=link.k1,
        minWithdrawable=MilliSatoshi(min_withdrawable * 1000),
        maxWithdrawable=MilliSatoshi(max_withdrawable * 1000),
        defaultDescription=link.title,
    )


@withdraw_ext_lnurl.get(
    "/cb/{unique_hash}",
    name="withdraw.api_lnurl_callback",
    summary="lnurl withdraw callback",
    description="""
        This endpoints allows you to put unique_hash, k1
        and a payment_request to get your payment_request paid.
    """,
    response_class=JSONResponse,
    response_description="JSON with status",
    responses={
        200: {"description": "status: OK"},
        400: {"description": "k1 is wrong or link open time or withdraw not working."},
        404: {"description": "withdraw link not found."},
        405: {"description": "withdraw link is spent."},
    },
    openapi_extra={"x-lnbits-local-lnurl": True},
)
async def api_lnurl_callback(
    unique_hash: str,
    k1: str,
    pr: str,
    id_unique_hash: str | None = None,
) -> LnurlErrorResponse | LnurlSuccessResponse:
    link = await get_withdraw_link_by_hash(unique_hash)
    if not link:
        return LnurlErrorResponse(reason="withdraw link not found.")

    if not link.enabled:
        return LnurlErrorResponse(reason="Withdraw link is disabled.")

    if link.is_expired:
        return LnurlErrorResponse(reason="Withdraw link has expired.")

    bolt11 = decode_bolt11(pr)
    if not bolt11.amount_msat:
        return LnurlErrorResponse(reason="0 amount invoices are not supported.")

    min_withdrawable, max_withdrawable = await min_max_withdrawable(link)

    if (
        min_withdrawable * 1000 > bolt11.amount_msat
        or bolt11.amount_msat > max_withdrawable * 1000
    ):
        return LnurlErrorResponse(reason="Amount not within limits.")

    if link.is_spent:
        return LnurlErrorResponse(reason="withdraw is spent.")

    if link.k1 != k1:
        return LnurlErrorResponse(reason="k1 is wrong.")

    now = int(datetime.now().timestamp())

    if now < link.open_time + link.wait_time:
        return LnurlErrorResponse(
            reason=f"Wait {link.open_time + link.wait_time - now} seconds."
        )

    if not id_unique_hash and link.is_unique:
        return LnurlErrorResponse(reason="id_unique_hash is required for this link.")

    if id_unique_hash and not await remove_unique_withdraw_link(link, id_unique_hash):
        if not check_unique_link(link, id_unique_hash):
            return LnurlErrorResponse(reason="id_unique_hash not found.")
        return LnurlErrorResponse(reason="Withdraw link changed. Please try again.")

    # Create a record with the id_unique_hash or unique_hash, if it already exists,
    # raise an exception thus preventing the same LNURL from being processed twice.
    try:
        await create_hash_check(id_unique_hash or unique_hash, k1)
    except Exception:
        return LnurlErrorResponse(reason="LNURL already being processed.")

    # allow some fluctuation (as the fiat price may have changed between the calls)
    max_withdrawable = round(max_withdrawable * 1.01)

    try:
        payment = await pay_invoice(
            wallet_id=link.wallet,
            payment_request=pr,
            max_sat=max_withdrawable,
            extra={"tag": "withdraw", "withdrawal_link_id": link.id},
        )
    except Exception as exc:
        # A failed status means nothing was sent: give the voucher back.
        failed = isinstance(exc, PaymentError) and exc.status == "failed"
        if id_unique_hash and failed:
            await restore_unique_withdraw_link(link, id_unique_hash)
        await delete_hash_check(id_unique_hash or unique_hash)
        return LnurlErrorResponse(reason=f"withdraw not working. {exc!s}")

    try:
        await increment_withdraw_link(link)
        # If the payment succeeds, delete the record with the unique_hash.
        # TODO: we delete this now: "If it has unique_hash, do not delete to prevent
        # the same LNURL from being processed twice."
        await delete_hash_check(id_unique_hash or unique_hash)

        if link.webhook_url:
            await dispatch_webhook(link, payment, pr)
        return LnurlSuccessResponse()
    except Exception as exc:
        # If payment fails, delete the hash stored so another attempt can be made.
        await delete_hash_check(id_unique_hash or unique_hash)
        return LnurlErrorResponse(reason=f"withdraw not working. {exc!s}")


def check_unique_link(link: WithdrawLink, unique_hash: str) -> bool:
    return any(
        unique_hash == shortuuid.uuid(name=link.id + link.unique_hash + x.strip())
        for x in link.usescsv.split(",")
        if x.strip()
    )


async def dispatch_webhook(
    link: WithdrawLink, payment: Payment, payment_request: str
) -> None:
    if not link.webhook_url:
        return
    try:
        url = httpx.URL(link.webhook_url)
        origin = f"{url.scheme}://{url.netloc.decode('ascii')}"
        # Only a literal administrator-approved origin grants a local exception.
        private_endpoint = (
            origin if origin in settings.lnbits_callback_url_rules else None
        )
        async with SafeHttpClient(
            read_body=False,
            private_endpoint=private_endpoint,
            allow_private_ips=(
                settings.lnbits_callback_allow_private_ips and private_endpoint is None
            ),
        ) as client:
            r: httpx.Response = await client.post(
                url,
                json={
                    "payment_hash": payment.payment_hash,
                    "payment_request": payment_request,
                    "lnurlw": link.id,
                    "body": json.loads(link.webhook_body) if link.webhook_body else "",
                },
                headers=(
                    json.loads(link.webhook_headers) if link.webhook_headers else None
                ),
                timeout=40,
            )
        payment.extra["wh_success"] = r.is_success
        payment.extra["wh_message"] = (
            "Webhook delivered." if r.is_success else "Webhook failed."
        )
        payment.extra["wh_response"] = ""
        await update_payment(payment)
    except Exception as exc:
        # webhook fails shouldn't cause the lnurlw to fail
        # since invoice is already paid
        logger.error("Webhook request failed: {}", type(exc).__name__)
        payment.extra["wh_success"] = False
        payment.extra["wh_message"] = "Webhook request failed."
        payment.extra["wh_response"] = ""
        await update_payment(payment)


# FOR LNURLs WHICH ARE UNIQUE
@withdraw_ext_lnurl.get(
    "/{unique_hash}/{id_unique_hash}",
    response_class=JSONResponse,
    name="withdraw.api_lnurl_multi_response",
    openapi_extra={"x-lnbits-local-lnurl": True},
)
async def api_lnurl_multi_response(
    request: Request, unique_hash: str, id_unique_hash: str
) -> LnurlWithdrawResponse | LnurlErrorResponse:
    link = await get_withdraw_link_by_hash(unique_hash)

    if not link:
        return LnurlErrorResponse(reason="Withdraw link does not exist.")

    if not link.enabled:
        return LnurlErrorResponse(reason="Withdraw link is disabled.")

    if link.is_expired:
        return LnurlErrorResponse(reason="Withdraw link has expired.")

    if link.is_spent:
        return LnurlErrorResponse(reason="Withdraw is spent.")

    if not check_unique_link(link, id_unique_hash):
        return LnurlErrorResponse(reason="id_unique_hash not found for this link.")

    url = request.url_for("withdraw.api_lnurl_callback", unique_hash=link.unique_hash)

    min_withdrawable, max_withdrawable = await min_max_withdrawable(link)

    callback_url = TypeAdapter(CallbackUrl).validate_python(
        f"{url!s}?id_unique_hash={id_unique_hash}"
    )
    return LnurlWithdrawResponse(
        callback=callback_url,
        k1=link.k1,
        minWithdrawable=MilliSatoshi(min_withdrawable * 1000),
        maxWithdrawable=MilliSatoshi(max_withdrawable * 1000),
        defaultDescription=link.title,
    )
