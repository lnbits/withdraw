import io
from http import HTTPStatus

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from lnbits.core.models import User
from lnbits.decorators import check_access_token, check_user_exists
from lnbits.helpers import template_renderer
from pydantic import UUID4

from .crud import chunks, get_withdraw_link
from .helpers import create_lnurl
from .models import WithdrawLink

withdraw_ext_generic = APIRouter()


def withdraw_renderer():
    return template_renderer(["withdraw/templates"])


@withdraw_ext_generic.get("/", response_class=HTMLResponse)
async def index(request: Request, user: User = Depends(check_user_exists)):
    return withdraw_renderer().TemplateResponse(
        "withdraw/index.html", {"request": request, "user": user.model_dump_json()}
    )


@withdraw_ext_generic.get("/{link_id}", response_class=HTMLResponse)
async def display(
    request: Request,
    link_id: str,
    access_token: str | None = Depends(check_access_token),
    usr: UUID4 | None = None,
):
    link = await get_withdraw_link(link_id, 0)

    if not link:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="Withdraw link does not exist."
        )

    if link.is_unique and link.uses > 1:
        user = await check_user_exists(request, access_token, usr)
        _check_link_owner(link, user)

    try:
        lnurl = create_lnurl(link, request)
    except ValueError as exc:
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc

    return withdraw_renderer().TemplateResponse(
        "withdraw/display.html",
        {
            "request": request,
            "spent": link.is_spent,
            "expired": link.is_expired,
            "lnurl_url": str(lnurl.url),
            "enabled": link.enabled,
        },
    )


@withdraw_ext_generic.get("/print/{link_id}", response_class=HTMLResponse)
async def print_qr(
    request: Request, link_id: str, user: User = Depends(check_user_exists)
):
    link = await _get_owned_withdraw_link(link_id, user)

    if link.is_expired:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail="Withdraw has expired."
        )

    if link.uses == 0:
        return withdraw_renderer().TemplateResponse(
            "withdraw/print_qr.html",
            {"request": request, "link": link.model_dump_json(), "unique": False},
        )
    links = []
    count = 0

    for _ in link.usescsv.split(","):
        linkk = await get_withdraw_link(link_id, count)
        if not linkk:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND, detail="Withdraw link does not exist."
            )
        try:
            lnurl = create_lnurl(linkk, request)
        except ValueError as exc:
            raise HTTPException(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                detail=str(exc),
            ) from exc
        links.append(str(lnurl.bech32))
        count = count + 1
    page_link = list(chunks(links, 2))
    linked = list(chunks(page_link, 5))

    expiry = link.expires_at

    if link.custom_url:
        return withdraw_renderer().TemplateResponse(
            "withdraw/print_qr_custom.html",
            {
                "request": request,
                "link": page_link,
                "unique": True,
                "custom_url": link.custom_url,
                "amt": link.max_withdrawable,
                "expiry": expiry.strftime("%Y-%m-%d") if expiry else None,
            },
        )

    return withdraw_renderer().TemplateResponse(
        "withdraw/print_qr.html",
        {
            "request": request,
            "link": linked,
            "expiry": expiry.strftime("%Y-%m-%d") if expiry else None,
            "unique": True,
        },
    )


@withdraw_ext_generic.get("/csv/{link_id}", response_class=HTMLResponse)
async def csv(request: Request, link_id: str, user: User = Depends(check_user_exists)):
    link = await _get_owned_withdraw_link(link_id, user)

    if link.is_expired:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail="Withdraw has expired."
        )

    if link.uses == 0:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail="Withdraw is spent."
        )

    buffer = io.StringIO()
    count = 0
    for _ in link.usescsv.split(","):
        linkk = await get_withdraw_link(link_id, count)
        if not linkk:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND, detail="Withdraw link does not exist."
            )
        try:
            lnurl = create_lnurl(linkk, request)
        except ValueError as exc:
            raise HTTPException(
                status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
                detail=str(exc),
            ) from exc
        buffer.write(f"{lnurl.bech32!s}\n")
        count += 1

    # Move buffer cursor to the beginning
    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=withdraw-links-{link_id}.csv"
        },
    )


async def _get_owned_withdraw_link(link_id: str, user: User) -> WithdrawLink:
    link = await get_withdraw_link(link_id)
    if not link:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="Withdraw link does not exist."
        )
    _check_link_owner(link, user)
    return link


def _check_link_owner(link: WithdrawLink, user: User) -> None:
    if link.wallet not in user.wallet_ids:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN, detail="Not your withdraw link."
        )
