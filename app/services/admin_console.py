"""Read models and guarded operations for the existing administration panel."""
import asyncio
import csv
import hashlib
import hmac
import io
import json
import math
import secrets
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import HTTPException, Request
from sqlalchemy import select, text

from app.core.settings import settings
from app.db.models import User, OutboxEvent, Payment, PendingAction
from app.core.security import sign_subscription_token

MSK = timezone(timedelta(hours=3))
PAGE_SIZE = 25
SECTIONS = {"overview", "users", "payments", "promos", "operations", "system"}

def aware(value):
    return value.replace(tzinfo=timezone.utc) if value and not value.tzinfo else value

def money(value):
    return f"{Decimal(value):,.0f}".replace(",", " ") + " ₽"

def human_bytes(value):
    value = max(0, int(value or 0))
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ"):
        if value < 1024 or unit == "ПБ":
            return f"{value:.1f}".replace(".0", "") + " " + unit
        value /= 1024

def user_state(user, now):
    end = aware(user.sub_end_date)
    if end and end <= now:
        return "expired"
    if not user.is_active:
        return "paused"
    return "unlimited" if end is None else "active"

def serialize_user(user, now):
    end = aware(user.sub_end_date)
    created = aware(user.created_at)
    state = user_state(user, now)
    return {
        "id": user.id, "telegram_id": user.telegram_id, "username": user.username or "",
        "state": state, "enabled": user.is_active,
        "status": {"active": "Активна", "unlimited": "Безлимит", "paused": "Приостановлена", "expired": "Истекла"}[state],
        "end": end.astimezone(MSK).strftime("%d.%m.%Y %H:%M") if end else "Без срока",
        "end_input": end.astimezone(MSK).strftime("%Y-%m-%d") if end else "",
        "days": max(0, math.ceil((end - now).total_seconds() / 86400)) if end else None,
        "created": created.astimezone(MSK).strftime("%d.%m.%Y") if created else "—",
        "created_iso": created.isoformat() if created else "",
        "traffic_bytes": max(0, int(user.traffic_total_bytes or 0)),
        "traffic": human_bytes(user.traffic_total_bytes),
        "os": getattr(user, "preferred_os", "android"),
        "referrer": getattr(user, "referrer_telegram_id", None),
    }

def build_report(users, payments, now, days=30):
    """Global totals are computed before any search or table filter."""
    now = aware(now)
    start = now.astimezone(MSK).date() - timedelta(days=days - 1)
    rows = [serialize_user(u, now) for u in users]
    states = Counter(u["state"] for u in rows)
    paid = [p for p in payments if p.status in ("success", "succeeded")]
    recent = [p for p in paid if aware(p.created_at).astimezone(MSK).date() >= start]
    revenue = sum((p.amount for p in recent), Decimal(0))
    all_revenue = sum((p.amount for p in paid), Decimal(0))
    by_day = Counter()
    registrations = Counter()
    for p in recent:
        by_day[aware(p.created_at).astimezone(MSK).date().isoformat()] += p.amount
    for u in users:
        if u.created_at:
            registrations[aware(u.created_at).astimezone(MSK).date().isoformat()] += 1
    series = [{"day": (start + timedelta(days=i)).isoformat(),
               "label": (start + timedelta(days=i)).strftime("%d.%m"),
               "revenue": float(by_day[(start + timedelta(days=i)).isoformat()]),
               "registrations": registrations[(start + timedelta(days=i)).isoformat()]}
              for i in range(days)]
    expiring = sum(u["state"] == "active" and u["days"] <= 7 for u in rows)
    return {"users": rows, "total_users": len(rows), "active": states["active"] + states["unlimited"],
            "finite": states["active"], "unlimited": states["unlimited"], "paused": states["paused"],
            "expired": states["expired"], "expiring": expiring,
            "new_users": sum(x["registrations"] for x in series),
            "traffic": human_bytes(sum(u["traffic_bytes"] for u in rows)),
            "revenue": money(revenue), "revenue_value": float(revenue), "all_revenue": money(all_revenue),
            "paid_count": len(recent), "average_payment": money(revenue / len(recent)) if recent else "—",
            "series": series, "period": days}

def filter_users(rows, query="", state="all", sort="newest"):
    query = query.strip().lower().lstrip("@")
    result = [u for u in rows if (not query or query in str(u["telegram_id"]) or query in u["username"].lower())
              and (state == "all" or state == u["state"] or
                   (state == "expiring" and u["state"] == "active" and u["days"] <= 7))]
    keys = {"newest": (lambda u: u["created_iso"], True),
            "traffic": (lambda u: u["traffic_bytes"], True),
            "expiry": (lambda u: u["days"] if u["days"] is not None else 10**9, False),
            "name": (lambda u: u["username"].lower() or str(u["telegram_id"]), False)}
    key, reverse = keys.get(sort, keys["newest"])
    return sorted(result, key=key, reverse=reverse)

def sign_value(value):
    return hmac.new(settings.ADMIN_PASSWORD.encode(), value.encode(), hashlib.sha256).hexdigest()

def csrf_token():
    value = f"{int(time.time())}.{secrets.token_hex(16)}"
    return value + "." + sign_value("admin-csrf:" + value)

def valid_csrf(token):
    try:
        timestamp, nonce, signature = token.split(".")
        age = time.time() - int(timestamp)
        return 0 <= age <= 43200 and len(nonce) == 32 and hmac.compare_digest(signature, sign_value("admin-csrf:" + timestamp + "." + nonce))
    except (ValueError, AttributeError):
        return False

async def protect_admin_post(request: Request):
    if request.method != "POST":
        return
    token = request.headers.get("X-Admin-CSRF")
    if not token and "application/json" not in request.headers.get("content-type", ""):
        token = (await request.form()).get("csrf_token")
    if not valid_csrf(token):
        raise HTTPException(403, "Обновите страницу и повторите действие.")

def selected_recipients(users, audience, selected, days, now):
    if audience not in {"finite", "active", "all", "selected"}:
        raise HTTPException(422, "Выберите получателей.")
    ids = set(selected)
    if audience == "selected" and (not ids or not ids <= {u.id for u in users}):
        raise HTTPException(422, "Выберите существующих пользователей.")
    recipients = []
    for u in users:
        state = user_state(u, now)
        include = (audience == "all" or audience == "selected" and u.id in ids or
                   audience == "finite" and state == "active" or
                   audience == "active" and state in {"active", "unlimited"})
        if include:
            # Days cannot replace an unlimited entitlement, even for an explicit selection.
            recipients.append({"id": u.id, "telegram_id": u.telegram_id, "username": u.username or "",
                               "before": aware(u.sub_end_date).isoformat() if u.sub_end_date else None,
                               "after": (max(aware(u.sub_end_date), now) + timedelta(days=days)).isoformat() if days and u.sub_end_date else None,
                               "extend": bool(days and u.sub_end_date), "enabled": u.is_active})
    if not recipients:
        raise HTTPException(422, "В выбранной группе нет пользователей.")
    return sorted(recipients, key=lambda recipient: recipient["id"])

def preview_signature(campaign_id, recipients, days, message):
    data = json.dumps({"id": campaign_id, "recipients": recipients, "days": days, "message": message}, sort_keys=True, ensure_ascii=False)
    return sign_value("admin-preview:" + data)

def safe_csv(rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["Telegram ID", "Username", "Статус", "Подписка до (МСК)", "Трафик (байт)", "Дата регистрации"])
    for u in rows:
        name = u["username"]
        if name.startswith(("=", "+", "-", "@", "\t", "\r")):
            name = "'" + name
        writer.writerow([u["telegram_id"], name, u["status"], u["end"], u["traffic_bytes"], u["created"]])
    return "\ufeff" + buffer.getvalue()

async def record_daily_traffic(session, count):
    if count > 0:
        await session.execute(text("""INSERT INTO admin_traffic_daily(day, bytes, updated_at)
            VALUES (:day, :count, now()) ON CONFLICT(day)
            DO UPDATE SET bytes=admin_traffic_daily.bytes+EXCLUDED.bytes, updated_at=now()"""),
            {"day": datetime.now(MSK).date(), "count": count})

async def system_status():
    """Fixed two-node inventory, bounded commands, no restarts and no log disclosure."""
    async def one(name, ip, local):
        script = """import json,time,pathlib,os,subprocess
services=['xray','nginx','vpn-api','vpn-bot','vpn-worker','vpn-xray-sync'] if LOCAL else ['xray','haproxy','xray-node-receiver','vpn-sync-guard']
r={s:subprocess.run(['systemctl','is-active',s],capture_output=True,text=True,timeout=2).stdout.strip() for s in services}
mem={}
for l in pathlib.Path('/proc/meminfo').read_text().splitlines():
 k,v=l.split(':',1);mem[k]=int(v.split()[0])*1024
p=pathlib.Path('/var/lib/vpn-path-health/status.json')
health=json.loads(p.read_text()) if p.exists() else None
v=os.statvfs('/')
print(json.dumps({'services':r,'load':os.getloadavg()[0],'cpu_count':os.cpu_count(),'memory_total':mem['MemTotal'],'memory_used':mem['MemTotal']-mem['MemAvailable'],'disk_total':v.f_blocks*v.f_frsize,'disk_used':(v.f_blocks-v.f_bavail)*v.f_frsize,'uptime':int(float(pathlib.Path('/proc/uptime').read_text().split()[0])),'health':health}))""".replace("LOCAL", "True" if local else "False")
        args = ["python3", "-c", script] if local else ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=3", "root@" + ip, "python3 -c " + __import__("shlex").quote(script)]
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 8)
            except asyncio.TimeoutError:
                proc.kill(); await proc.wait(); raise
            if proc.returncode:
                raise ValueError("node unavailable")
            result = json.loads(out)
            health = result.get("health") or {}
            stamp = health.get("timestamp_utc")
            fresh = bool(stamp and (datetime.now(timezone.utc) - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds() < 360)
            result.update(name=name, ip=ip, available=True, healthy=bool(fresh and health.get("healthy")),
                          memory=f"{human_bytes(result['memory_used'])} / {human_bytes(result['memory_total'])}",
                          memory_percent=round(result['memory_used']/result['memory_total']*100),
                          disk=f"{human_bytes(result['disk_used'])} / {human_bytes(result['disk_total'])}",
                          uptime_text=f"{result['uptime']//86400} д {result['uptime']//3600%24} ч", checked=datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(MSK).strftime("%d.%m.%Y %H:%M МСК") if stamp else None)
            return result
        except Exception:
            return {"name": name, "ip": ip, "available": False, "healthy": False, "services": {}}
    return await asyncio.gather(one("Финляндия", "150.251.152.126", True), one("Москва", "132.243.230.173", False))
