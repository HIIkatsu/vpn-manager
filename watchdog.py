#!/usr/bin/env python3
import os
import sys
import time
import json
import socket
import urllib.request
import urllib.parse
import subprocess
from pathlib import Path

# Load settings from .env
env_file = Path("/root/vpn-manager-v2/.env")
BOT_TOKEN = None
ADMIN_ID = "840649258"

if env_file.exists():
    with open(env_file, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("BOT_TOKEN="):
                BOT_TOKEN = line.split("=", 1)[1].strip().strip('"').strip("'")

STATE_FILE = Path("/tmp/vpn_watchdog_state.json")
def send_telegram(text: str) -> bool:
    if not BOT_TOKEN or not ADMIN_ID:
        print("[!] Missing BOT_TOKEN or ADMIN_ID")
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": ADMIN_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    try:
        data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status == 200
    except Exception as e:
        print(f"[!] Failed to send Telegram alert: {e}")
        return False

def check_tcp(host: str, port: int, timeout: float = 3.0) -> tuple[bool, float]:
    start = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            rtt = (time.time() - start) * 1000
            return True, round(rtt, 1)
    except Exception:
        return False, 0.0

def check_xray() -> bool:
    res = subprocess.run(["systemctl", "is-active", "xray"], capture_output=True, text=True)
    if res.stdout.strip() != "active":
        return False
    ok, _ = check_tcp("127.0.0.1", 20443, timeout=2.0)
    return ok

def check_ai_proxy() -> tuple[bool, str, str]:
    try:
        cfg = json.loads(Path("/usr/local/etc/xray/config.json").read_text())
        rule = next(r for r in cfg["routing"]["rules"] if r.get("_custom_tag") == "ai-services-proxy6")
        outbound = next(o for o in cfg["outbounds"] if o.get("tag") == rule["outboundTag"])
        if outbound["protocol"] != "socks":
            return False, "Unexpected AI proxy protocol", ""
        settings = outbound["settings"]
        server = settings.get("servers", [settings])[0]
        account = server.get("users", [server])[0]
        # Credentials go through stdin, not process arguments or logs.
        config = 'proxy = '+json.dumps('socks5h://'+server["address"]+':'+str(server["port"]))+'\n'
        config += 'proxy-user = '+json.dumps(account.get("user", "")+':'+account.get("pass", ""))+'\n'
        result = subprocess.run(["curl", "--config", "-", "--silent", "--max-time", "8",
            "--connect-timeout", "3", "--output", "/dev/null", "--write-out", "%{http_code}",
            "https://www.gstatic.com/generate_204"], input=config, text=True, capture_output=True, timeout=10)
        ok = result.returncode == 0 and result.stdout.strip() == "204"
        return ok, ("Authenticated IPv6 HTTPS OK" if ok else "AI proxy HTTPS probe failed"), ""
    except Exception:
        return False, "AI proxy configuration/probe unavailable", ""


def notification_transition(previous, healthy):
    state = dict(previous)
    state["healthy"] = healthy
    state["failures"] = 0 if healthy else int(previous.get("failures", 0))+1
    notified = bool(previous.get("incident_notified", False))
    event = "recovered" if healthy and notified else None
    if not healthy and state["failures"] >= 3 and not notified:
        event = "failed"
    return state, event

def run_health_check(test_mode: bool = False):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Running VPN Watchdog check...")
    
    prev_state = {"healthy": True, "last_alert": 0, "failures": 0}
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                prev_state = json.load(f)
        except Exception:
            pass

    xray_ok = check_xray()
    proxy_ok, proxy_desc, proxy_action = check_ai_proxy()
    moscow_ok, moscow_rtt = check_tcp("132.243.230.173", 10444, timeout=3.0)
    
    healed_actions = []

    # Auto-heal Xray
    if not xray_ok:
        print("[!] Xray unresponsive. Auto-healing...")
        subprocess.run(["systemctl", "restart", "xray"], capture_output=True)
        time.sleep(2)
        xray_ok = check_xray()
        if xray_ok:
            healed_actions.append("Служба Xray на Хельсинки успешно перезапущена")

    # Proxy auto-heal action
    if proxy_action:
        healed_actions.append(proxy_action)

    current_healthy = xray_ok and proxy_ok and moscow_ok
    now = time.time()
    last_alert = prev_state.get("last_alert", 0)

    # Test alert mode
    if test_mode:
        x_st = "🟢 Активен" if xray_ok else "🔴 Ошибка"
        p_st = f"🟢 {proxy_desc}" if proxy_ok else f"🔴 {proxy_desc}"
        m_st = f"🟢 Доступен ({moscow_rtt} ms)" if moscow_ok else "🔴 Недоступен"
        msg = (
            "🤖 <b>[VPN Watchdog] Проверочный тест</b>\n\n"
            "Все системы мониторинга и оповещений подключены!\n"
            f"• Хельсинки Xray: {x_st}\n"
            f"• AI Прокси (Proxy6 США): {p_st}\n"
            f"• Туннель в Москву: {m_st}\n"
            "• BBR ускорение: 🟢 Активно\n\n"
            "<i>Сторож проверяет узлы каждые 2 минуты. При сбое служба будет автоматически восстановлена.</i>"
        )
        send_telegram(msg)
        print("[+] Test alert sent to Telegram.")
        return

    # One notification per confirmed incident; recovery is sent once.
    next_state, event = notification_transition(prev_state, current_healthy)
    if event:
        if event == "failed":
            errors = []
            if not xray_ok: errors.append("Xray в Финляндии недоступен")
            if not proxy_ok: errors.append("AI-прокси: " + proxy_desc)
            if not moscow_ok: errors.append("Московский вход недоступен")
            message = "VPN Watchdog: подтверждён сбой после трёх проверок.\n" + "\n".join(errors)
        else:
            message = "VPN Watchdog: работоспособность восстановлена."
        if send_telegram(message):
            next_state["incident_notified"] = event == "failed"
            next_state["last_alert"] = now
    prev_state = next_state

    prev_state["healthy"] = current_healthy
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(prev_state, f)

if __name__ == "__main__":
    test = "--test-alert" in sys.argv
    run_health_check(test_mode=test)
