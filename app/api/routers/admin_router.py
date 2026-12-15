import asyncio
import logging
import subprocess
import time
from datetime import datetime, timedelta, timezone
from html import escape
from uuid import uuid4
from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import cast, String, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import joinedload
from app.api.dependencies.common import get_read_session, get_write_session, get_current_admin
from app.api.utils.subscription import format_bytes
from app.core.security import sign_subscription_token
from app.core.settings import settings
from app.db.models import PendingAction, User
from app.db.models.promocode import Promocode
from app.db.database import async_session_maker
from app.services.transaction import session_scope
from app.services.traffic_stats_service import TrafficStatsService
from app.services.user_lifecycle import delete_user_with_relations
from app.services.xray_manager import XrayManager
from app.services.node_sync import ActivePushDispatcher

import csv, json, math, hashlib, hmac, io
from decimal import Decimal
from uuid import UUID
from typing import Literal
from pydantic import BaseModel, Field
from fastapi import HTTPException
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, text
from app.db.models import Payment, OutboxEvent
from app.services.admin_console import (MSK, PAGE_SIZE, SECTIONS, aware, money, human_bytes, build_report, filter_users, serialize_user, csrf_token, protect_admin_post, selected_recipients, preview_signature, safe_csv, system_status)

router = APIRouter(dependencies=[Depends(protect_admin_post)])
templates = Jinja2Templates(directory="app/templates")
logger = logging.getLogger(__name__)

@router.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request, q: str = "", section: str = "overview", state: str = "all", sort: str = "newest", page: int = 1, period: int = 30, username: str = Depends(get_current_admin), session: AsyncSession = Depends(get_read_session)):
    now = datetime.now(timezone.utc)
    period = period if period in (7, 30, 90) else 30
    section = section if section in SECTIONS else "overview"
    users_db = list((await session.scalars(select(User).order_by(User.id))).all())
    payments_db = list((await session.scalars(select(Payment).order_by(Payment.created_at.desc()))).all())
    report = build_report(users_db, payments_db, now, period)
    filtered = filter_users(report["users"], q[:80], state, sort)
    pages = max(1, math.ceil(len(filtered) / PAGE_SIZE)); page = max(1, min(page, pages))
    pending = list((await session.scalars(select(PendingAction).options(joinedload(PendingAction.user)).order_by(PendingAction.created_at))).all())
    events = list((await session.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at.desc()).limit(100))).all())
    counts = dict((await session.execute(select(OutboxEvent.status, func.count()).group_by(OutboxEvent.status))).all())
    users_by_id = {u.id: u for u in users_db}
    payment_rows = [{"id": p.id, "user_id": p.user_id, "telegram_id": users_by_id[p.user_id].telegram_id if p.user_id in users_by_id else "—", "username": users_by_id[p.user_id].username if p.user_id in users_by_id else "", "amount": money(p.amount), "amount_value": float(p.amount), "status": p.status, "status_label": {"success":"Оплачен", "succeeded":"Оплачен", "pending":"Ожидает оплаты", "canceled":"Отменён", "invalid_amount":"Неверная сумма"}.get(p.status,p.status), "date": aware(p.created_at).astimezone(MSK).strftime("%d.%m.%Y %H:%M"), "payment_id": p.payment_id} for p in payments_db]
    history = []
    for e in events:
        try: payload = json.loads(e.payload_json)
        except (ValueError, TypeError): payload = {}
        history.append({"id":e.id,"type":e.event_type,"status":e.status,"attempts":e.attempts,"user":payload.get("telegram_id",e.aggregate_id),"date":aware(e.created_at).astimezone(MSK).strftime("%d.%m %H:%M"),"target":payload.get("target_node", ""),"days":payload.get("days"),"notification":payload.get("notification"),"summary":payload.get("title", ""),"error":("Доставка не подтверждена" if "unconfirmed" in (e.last_error or "") else "Чат недоступен" if "permanent:" in (e.last_error or "") else "Ошибка доставки, проверьте узел" if e.last_error else "")})
    daily = dict((await session.execute(text("SELECT day, bytes FROM admin_traffic_daily WHERE day >= :start ORDER BY day"),{"start":now.astimezone(MSK).date()-timedelta(days=period-1)})).all())
    for d in report["series"]: d["traffic"] = daily.get(datetime.fromisoformat(d["day"]).date())
    promos = list((await session.scalars(select(Promocode).order_by(Promocode.id.desc()))).all())
    promo_rows=[{"id":p.id,"code":p.code,"days":p.reward_days,"used":p.used_count,"max":p.max_uses,"remaining":max(0,p.max_uses-p.used_count),"expired":bool(p.expires_at and aware(p.expires_at)<=now)} for p in promos]
    context={"request":request,"section":section,"report":report,"users":filtered[(page-1)*PAGE_SIZE:page*PAGE_SIZE],"filtered_count":len(filtered),"query":q[:80],"state":state,"sort":sort,"page":page,"pages":pages,"payments":payment_rows,"promos":promo_rows,"pending":[{"id":p.id,"type":p.action_type,"user":p.user.telegram_id if p.user else (p.payload or {}).get("telegram_id","—")} for p in pending],"history":history,"queue_counts":counts,"csrf_token":csrf_token(),"now_label":now.astimezone(MSK).strftime("%d.%m.%Y, %H:%M"),"nodes":await system_status() if section=="system" else [],"username":username}
    return templates.TemplateResponse(request=request,name="admin.html",context=context,headers={"Cache-Control":"no-store","X-Frame-Options":"DENY"})

@router.get("/admin/assets/{filename}")
async def admin_asset(filename: str, admin=Depends(get_current_admin)):
    if filename not in {"admin.css", "admin.js"}: raise HTTPException(404)
    return FileResponse("app/static/"+filename, headers={"Cache-Control":"private, max-age=3600"})

@router.get("/admin/users/export")
async def admin_export(q: str="", state: str="all", admin=Depends(get_current_admin),session: AsyncSession=Depends(get_read_session)):
    users=list((await session.scalars(select(User))).all())
    rows=filter_users([serialize_user(u,datetime.now(timezone.utc)) for u in users],q[:80],state)
    return Response(safe_csv(rows),media_type="text/csv; charset=utf-8",headers={"Content-Disposition":"attachment; filename=ankovpn-users.csv","Cache-Control":"no-store"})

@router.get("/admin/payments/export")
async def admin_payments_export(admin=Depends(get_current_admin),session:AsyncSession=Depends(get_read_session)):
    rows=list((await session.scalars(select(Payment).order_by(Payment.created_at.desc()))).all())
    buffer=io.StringIO(newline="");writer=csv.writer(buffer)
    writer.writerow(["ID","User ID","Сумма, RUB","Статус","Создан, МСК","ID платежа"])
    for p in rows:
        payment_id=p.payment_id
        if payment_id.startswith(("=","+","-","@")):payment_id="'"+payment_id
        writer.writerow([p.id,p.user_id,str(p.amount),p.status,aware(p.created_at).astimezone(MSK).strftime("%d.%m.%Y %H:%M"),payment_id])
    return Response("\ufeff"+buffer.getvalue(),media_type="text/csv; charset=utf-8",headers={"Content-Disposition":"attachment; filename=ankovpn-payments.csv","Cache-Control":"no-store"})

@router.get("/admin/users/{user_id}")
async def admin_user_detail(user_id:int,admin=Depends(get_current_admin),session:AsyncSession=Depends(get_read_session)):
    u=await session.get(User,user_id)
    if not u: raise HTTPException(404,"Пользователь не найден.")
    result=serialize_user(u,datetime.now(timezone.utc))
    expires=int(time.time())+settings.SUBSCRIPTION_TOKEN_TTL_SECONDS
    result.update(uuid=u.vless_uuid,subscription_url=f"https://{settings.WEBHOOK_URL_DOMAIN}/webhook/sub/{u.vless_uuid}?exp={expires}&sig={sign_subscription_token(u.vless_uuid,expires)}")
    ps=list((await session.scalars(select(Payment).where(Payment.user_id==u.id).order_by(Payment.created_at.desc()).limit(20))).all())
    result["payments"]=[{"amount":money(p.amount),"status":p.status,"date":aware(p.created_at).astimezone(MSK).strftime("%d.%m.%Y %H:%M")} for p in ps]
    result["paid_total"]=money(sum((p.amount for p in ps if p.status in ("success", "succeeded")),Decimal(0)))
    return JSONResponse(result,headers={"Cache-Control":"no-store"})

class CampaignInput(BaseModel):
    audience: Literal["finite","active","all","selected"] = "finite"
    selected: list[int] = Field(default_factory=list,max_length=1000)
    days: int = Field(default=0,ge=0,le=3650)
    message: str = Field(default="",max_length=3500)

class CampaignCommit(CampaignInput):
    campaign_id: UUID
    effective_at: datetime
    signature: str = Field(max_length=128)

@router.post("/admin/campaign/preview")
async def admin_campaign_preview(data:CampaignInput,admin=Depends(get_current_admin),session:AsyncSession=Depends(get_read_session)):
    if not data.days and not data.message.strip(): raise HTTPException(422,"Введите сообщение или количество дней.")
    now=datetime.now(timezone.utc)
    users=list((await session.scalars(select(User))).all())
    recipients=selected_recipients(users,data.audience,data.selected,data.days,now)
    campaign=str(uuid4());message=data.message.strip()
    return {"campaign_id":campaign,"effective_at":now.isoformat(),"signature":preview_signature(campaign,recipients,data.days,message),"recipients":recipients,"count":len(recipients),"extended":sum(r["extend"] for r in recipients),"unlimited_preserved":sum(r["before"] is None for r in recipients),"reactivated":sum(r["extend"] and not r["enabled"] for r in recipients),"message":message,"days":data.days}

@router.post("/admin/campaign/commit")
async def admin_campaign_commit(data:CampaignCommit,admin=Depends(get_current_admin),session:AsyncSession=Depends(get_write_session)):
    campaign=str(data.campaign_id);key="admin.campaign:"+campaign
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"),{"key":int(hashlib.sha256(key.encode()).hexdigest()[:15],16)})
    existing=await session.scalar(select(OutboxEvent).where(OutboxEvent.dedup_key==key))
    if existing: return {"ok":True,"duplicate":True,**json.loads(existing.payload_json)}
    effective=aware(data.effective_at);now=datetime.now(timezone.utc)
    if not effective or not 0<=(now-effective).total_seconds()<=600:raise HTTPException(409,"Предпросмотр устарел. Проверьте получателей ещё раз.")
    users=list((await session.scalars(select(User).order_by(User.id).with_for_update())).all())
    recipients=selected_recipients(users,data.audience,data.selected,data.days,effective)
    message=data.message.strip()
    expected=preview_signature(campaign,recipients,data.days,message)
    if not hmac.compare_digest(expected,data.signature):raise HTTPException(409,"Подписки изменились после предпросмотра. Проверьте получателей ещё раз.")
    if not data.days and not message:raise HTTPException(422,"Пустая операция.")
    by_id={u.id:u for u in users};extended=0
    from app.db.repositories.outbox_repo import OutboxRepository
    for recipient in recipients:
        u=by_id[recipient["id"]]
        if recipient["extend"]:
            u.sub_end_date=datetime.fromisoformat(recipient["after"]);extended+=1
            if not u.is_active or aware(datetime.fromisoformat(recipient["before"])) <= effective:
                u.is_active=True
                await OutboxRepository(session).enqueue(event_type="xray.add_client",aggregate_type="user",aggregate_id=str(u.id),dedup_key=f"admin.restore:{campaign}:{u.id}",payload_json=json.dumps({"telegram_id":u.telegram_id,"uuid":u.vless_uuid}))
        if message:
            session.add(OutboxEvent(event_type="telegram.admin_notification",aggregate_type="user",aggregate_id=str(u.id),dedup_key=f"admin.notify:{campaign}:{u.id}",payload_json=json.dumps({"telegram_id":u.telegram_id,"message":message,"campaign_id":campaign},ensure_ascii=False),status="pending"))
    summary={"campaign_id":campaign,"count":len(recipients),"extended":extended,"messages":len(recipients) if message else 0,"days":data.days,"title":"Рассылка и компенсация" if data.days and message else "Массовое продление" if data.days else "Рассылка","actor":admin,"recipient_ids":[r["id"] for r in recipients]}
    session.add(OutboxEvent(event_type="admin.campaign",aggregate_type="campaign",aggregate_id=campaign,dedup_key=key,payload_json=json.dumps(summary,ensure_ascii=False),status="processed",processed_at=now))
    return {"ok":True,"duplicate":False,**summary}

@router.post("/admin/user/add")
async def admin_user_add(
    telegram_id: str = Form(...), session: AsyncSession = Depends(get_write_session), admin=Depends(get_current_admin)
):
    if not telegram_id.isdigit() or not 0 < int(telegram_id) < 2**63:
        raise HTTPException(422, "Введите корректный Telegram ID.")
    action = PendingAction(action_type="add", payload={"telegram_id": telegram_id, "vless_uuid": str(uuid4())})
    session.add(action)
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/user/toggle")
async def admin_user_toggle(
    user_id: int = Form(...), session: AsyncSession = Depends(get_write_session), admin=Depends(get_current_admin)
):
    user = await session.get(User, user_id)
    if user:
        action_type = "toggle_disable" if user.is_active else "toggle_enable"
        action = PendingAction(action_type=action_type, user_id=user.id, payload={"telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid})
        session.add(action)
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/user/add_days")
async def admin_user_add_days(
    user_id: int = Form(...),
    days: int = Form(...),
    session: AsyncSession = Depends(get_write_session),
    admin=Depends(get_current_admin),
):
    user = await session.get(User, user_id)
    if user and user.sub_end_date is None:
        raise HTTPException(409, "У пользователя уже безлимитная подписка.")
    if not 1 <= days <= 3650:
        raise HTTPException(422, "Количество дней: от 1 до 3650.")
    if user and days > 0:
        now = datetime.now(timezone.utc)
        base_date = user.sub_end_date if user.sub_end_date and user.sub_end_date > now else now
        user.sub_end_date = base_date + timedelta(days=days)
        session.add(PendingAction(action_type="toggle_enable", user_id=user.id, payload={"telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid}))
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/user/set_infinite")
async def admin_user_set_infinite(
    user_id: int = Form(...),
    session: AsyncSession = Depends(get_write_session),
    admin=Depends(get_current_admin),
):
    user = await session.get(User, user_id)
    if user:
        user.sub_end_date = None
        session.add(PendingAction(action_type="toggle_enable", user_id=user.id, payload={"telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid}))
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/user/reset_traffic")
async def admin_user_reset_traffic(
    user_id: int = Form(...),
    session: AsyncSession = Depends(get_write_session),
    admin=Depends(get_current_admin),
):
    user = await session.get(User, user_id)
    if user:
        user.traffic_total_bytes = 0
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/user/delete")
async def admin_user_delete(
    user_id: int = Form(...), session: AsyncSession = Depends(get_write_session), admin=Depends(get_current_admin)
):
    user = await session.get(User, user_id)
    if user:
        action = PendingAction(action_type="delete", user_id=user.id, payload={"telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid})
        session.add(action)
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/promo/add")
async def admin_promo_add(
    code: str = Form(...),
    reward_days: int = Form(...),
    max_uses: int = Form(...),
    session: AsyncSession = Depends(get_write_session),
    admin=Depends(get_current_admin)
):
    code = code.strip().upper()
    if not 1 <= len(code) <= 32 or not all(c.isascii() and (c.isalnum() or c in "-_") for c in code) or not 1 <= reward_days <= 3650 or not 1 <= max_uses <= 100000:
        raise HTTPException(422, "Проверьте код, количество дней и лимит использований.")
    if await session.scalar(select(Promocode).where(Promocode.code == code)):
        raise HTTPException(409, "Такой промокод уже существует.")
    promo = Promocode(code=code, reward_days=reward_days, max_uses=max_uses)
    session.add(promo)
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/promo/delete")
async def admin_promo_delete(
    promo_id: int = Form(...),
    session: AsyncSession = Depends(get_write_session),
    admin=Depends(get_current_admin)
):
    promo = await session.get(Promocode, promo_id)
    if promo:
        await session.delete(promo)
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/apply")
async def admin_apply(admin=Depends(get_current_admin)):
    async with session_scope(async_session_maker) as session:
        result = await session.execute(select(PendingAction).options(joinedload(PendingAction.user)).order_by(PendingAction.created_at.asc()).with_for_update(of=PendingAction, skip_locked=True))
        db_actions = result.scalars().all()
        if not db_actions:
            return RedirectResponse(url="/admin", status_code=303)

        import json, time
        from app.db.repositories.outbox_repo import OutboxRepository
        outbox = OutboxRepository(session)

        for db_action in db_actions:
            action_type = db_action.action_type
            user = db_action.user
            payload = db_action.payload or {}

            tg_id = user.telegram_id if user else payload.get("telegram_id")
            uuid_val = user.vless_uuid if user else payload.get("vless_uuid")

            if action_type == "add":
                existing_user = await session.scalar(select(User).where(User.telegram_id == int(tg_id)))
                if not existing_user:
                    user_to_add = User(telegram_id=int(tg_id), vless_uuid=uuid_val, is_active=True)
                    session.add(user_to_add)
                    await session.flush()
                    user = user_to_add
                else:
                    existing_user.is_active = True
                    user = existing_user

                await outbox.enqueue(
                    event_type="xray.add_client", aggregate_type="user", aggregate_id=str(user.id),
                    dedup_key=f"xray.add_client:{user.id}:admin_{int(time.time())}_{db_action.id}",
                    payload_json=json.dumps({"telegram_id": user.telegram_id, "uuid": str(user.vless_uuid)})
                )
            elif action_type == "toggle_disable" and user:
                user.is_active = False
                await outbox.enqueue(
                    event_type="xray.remove_client", aggregate_type="user", aggregate_id=str(user.id),
                    dedup_key=f"xray.remove_client:{user.id}:admin_{int(time.time())}_{db_action.id}",
                    payload_json=json.dumps({"telegram_id": user.telegram_id})
                )
            elif action_type == "toggle_enable" and user:
                user.is_active = True
                await outbox.enqueue(
                    event_type="xray.add_client", aggregate_type="user", aggregate_id=str(user.id),
                    dedup_key=f"xray.add_client:{user.id}:admin_{int(time.time())}_{db_action.id}",
                    payload_json=json.dumps({"telegram_id": user.telegram_id, "uuid": str(user.vless_uuid)})
                )
            elif action_type == "delete" and user:
                await delete_user_with_relations(session, user)

            await session.delete(db_action)

    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/user/set_date")
async def admin_user_set_date(
    user_id: int = Form(...),
    end_date: str = Form(...),
    session: AsyncSession = Depends(get_write_session),
    admin=Depends(get_current_admin)
):
    user = await session.get(User, user_id)
    if user and end_date:
        try:
            parsed_date = datetime.strptime(end_date, "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=MSK).astimezone(timezone.utc)
        except ValueError:
            raise HTTPException(422, "Проверьте дату окончания.")
        user.sub_end_date = parsed_date
        session.add(PendingAction(action_type="toggle_enable", user_id=user.id, payload={"telegram_id": user.telegram_id, "vless_uuid": user.vless_uuid}))
    return RedirectResponse(url="/admin", status_code=303)

@router.post("/admin/pending/cancel")
async def admin_pending_cancel(
    action_id: int = Form(...),
    session: AsyncSession = Depends(get_write_session),
    admin=Depends(get_current_admin)
):
    action = await session.get(PendingAction, action_id)
    if action:
        await session.delete(action)
    return RedirectResponse(url="/admin", status_code=303)

@router.get("/admin/logout")
async def admin_logout():
    return Response(status_code=401, headers={"WWW-Authenticate": "Basic"})

@router.get("/admin/audit")
async def admin_audit_dashboard(admin=Depends(get_current_admin)):
    return RedirectResponse("/admin?section=system",status_code=303)
