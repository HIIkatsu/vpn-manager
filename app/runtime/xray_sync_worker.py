import asyncio
import json
import logging
import os
import tempfile
import grpc
from typing import Dict, Set

from sqlalchemy import select

from app.core.settings import settings
from app.db.database import async_session_maker
from app.db.models import User
from app.grpc.xray_api.app.proxyman.command import command_pb2, command_pb2_grpc
from app.grpc.xray_api.common.protocol import user_pb2
from app.grpc.xray_api.common.serial import typed_message_pb2
from app.services.xray_manager import _build_vless_account_message, XrayManager
from app.services.node_sync import ActivePushDispatcher

logger = logging.getLogger("xray_sync_worker")


def _build_db_state(users) -> Dict[str, str]:
    """Build Xray desired state for primary and extra per-device credentials."""
    state: Dict[str, str] = {}
    for user in users:
        state[user.vless_uuid] = str(user.telegram_id)
        for device in list(getattr(user, 'extra_devices', None) or []):
            device_uuid = device.get('uuid')
            if device_uuid:
                state[device_uuid] = f"{user.telegram_id}__device_{device_uuid}"
    return state

class XraySyncWorker:
    def __init__(self, interval: int = 10, concurrency: int = 50):
        self.interval = interval
        self.concurrency = concurrency
        self.local_state: Dict[str, str] = {}  # vless_uuid -> telegram_id (as email)
        self.channel = None
        self.stub = None
        self.target = "127.0.0.1:10085"
        self.tags = ["vless-smart"]
        self.dispatcher = ActivePushDispatcher()
        self.sync_counter = 0

    async def initialize(self):
        manager = XrayManager()
        target, tags = await manager._get_current_config()
        self.target = target
        if tags:
            self.tags = tags
        self._connect()

    def _connect(self):
        if self.channel:
            asyncio.create_task(self.channel.close())
        
        options = [
            ("grpc.keepalive_time_ms", 30000),
            ("grpc.keepalive_timeout_ms", 10000),
            ("grpc.keepalive_permit_without_calls", 1),
            ("grpc.max_receive_message_length", 16 * 1024 * 1024),
            ("grpc.max_send_message_length", 16 * 1024 * 1024),
            ("grpc.initial_reconnect_backoff_ms", 500),
            ("grpc.max_reconnect_backoff_ms", 5000),
        ]
        self.channel = grpc.aio.insecure_channel(self.target, options=options)
        self.stub = command_pb2_grpc.HandlerServiceStub(self.channel)
        logger.info(f"Connected to Xray gRPC at {self.target} with tags {self.tags}")

    async def _add_user_to_tag(self, uuid: str, email: str, tag: str) -> bool:
        flow = "" if any(t in tag.lower() for t in ("ws", "xhttp")) else "xtls-rprx-vision"
        account_bytes = _build_vless_account_message(uuid, flow=flow)
        typed_account = typed_message_pb2.TypedMessage(
            type="xray.proxy.vless.Account", 
            value=account_bytes
        )
        user = user_pb2.User(email=email, account=typed_account)
        operation = command_pb2.AddUserOperation(user=user)
        op_typed = typed_message_pb2.TypedMessage(
            type="xray.app.proxyman.command.AddUserOperation", 
            value=operation.SerializeToString()
        )
        request = command_pb2.AlterInboundRequest(tag=tag, operation=op_typed)
        try:
            await self.stub.AlterInbound(request, timeout=5.0)
            return True
        except grpc.RpcError as e:
            if "already exists" in str(e.details()).lower():
                try:
                    await self._remove_user_from_tag(email, tag)
                    await self.stub.AlterInbound(request, timeout=5.0)
                    return True
                except Exception as retry_exc:
                    logger.warning(f"Re-add to {tag} after remove failed: {type(retry_exc).__name__}")
                    raise
            raise e

    async def _remove_user_from_tag(self, email: str, tag: str) -> bool:
        operation = command_pb2.RemoveUserOperation(email=email)
        op_typed = typed_message_pb2.TypedMessage(
            type="xray.app.proxyman.command.RemoveUserOperation", 
            value=operation.SerializeToString()
        )
        request = command_pb2.AlterInboundRequest(tag=tag, operation=op_typed)
        try:
            await self.stub.AlterInbound(request, timeout=5.0)
            return True
        except grpc.RpcError as e:
            if "not found" in str(e.details()).lower():
                return True
            raise e

    async def _check_amnesia(self) -> bool:
        """
        Отправляет тестовый запрос на первого попавшегося юзера из local_state.
        Если Xray возвращает 'already exists' — всё супер, память на месте.
        Если запрос проходит успешно (без ошибки) — значит Xray был пуст, у него амнезия!
        """
        if not self.local_state:
            return True
            
        uuid = next(iter(self.local_state.keys()))
        email = self.local_state[uuid]
        tag = self.tags[0]
        
        flow = "" if any(t in tag.lower() for t in ("ws", "xhttp")) else "xtls-rprx-vision"
        account_bytes = _build_vless_account_message(uuid, flow=flow)
        typed_account = typed_message_pb2.TypedMessage(type="xray.proxy.vless.Account", value=account_bytes)
        user = user_pb2.User(email=email, account=typed_account)
        operation = command_pb2.AddUserOperation(user=user)
        op_typed = typed_message_pb2.TypedMessage(type="xray.app.proxyman.command.AddUserOperation", value=operation.SerializeToString())
        request = command_pb2.AlterInboundRequest(tag=tag, operation=op_typed)
        
        try:
            await self.stub.AlterInbound(request, timeout=2.0)
            return False # Успех = юзера не было! Амнезия ядра!
        except grpc.RpcError as e:
            if "already exists" in str(e.details()).lower():
                return True # Всё хорошо
            raise e

    async def process_add(self, uuid: str, email: str, sem: asyncio.Semaphore):
        async with sem:
            for tag in self.tags:
                await self._add_user_to_tag(uuid, email, tag)
            # Push to Moscow node
            ok, error = await self.dispatcher.add_client(telegram_id=email, uuid=uuid, target_nodes=["Russia"])
            if not ok:
                raise RuntimeError(f"Failed to push add_client {email} to Moscow: {error}")

    async def process_remove(self, email: str, sem: asyncio.Semaphore):
        async with sem:
            for tag in self.tags:
                await self._remove_user_from_tag(email, tag)
            # Push remove to Moscow node
            ok, error = await self.dispatcher.remove_client(telegram_id=email, target_nodes=["Russia"])
            if not ok:
                raise RuntimeError(f"Failed to push remove_client {email} to Moscow: {error}")

    async def sync_loop(self):
        await self.initialize()
        logger.info("XraySyncWorker started. Waiting for the first DB sync...")
        
        while True:
            try:
                # 1. Запрашиваем активных пользователей из БД
                async with async_session_maker() as session:
                    users = (
                        await session.execute(select(User).where(User.is_active.is_(True)))
                    ).scalars().all()
                    
                db_state = _build_db_state(users)
                db_uuids = set(db_state.keys())
                local_uuids = set(self.local_state.keys())
                
                # 2. Вычисляем дельты (Smart Delta Sync)
                to_add_uuids = db_uuids - local_uuids
                to_remove_uuids = local_uuids - db_uuids
                
                if not to_add_uuids and not to_remove_uuids:
                    # Если нет изменений, проверяем ядро на "амнезию" (случайный рестарт Xray)
                    if not await self._check_amnesia():
                        logger.warning("Amnesia detected! Xray core lost its memory. Triggering Full Sync.")
                        self.local_state.clear()
                        continue
                    
                    self.sync_counter += 1
                    # Каждые 30 циклов (5 минут) проверяем синхронность с Москвой
                    if self.sync_counter >= 30:
                        self.sync_counter = 0
                        for u, email in db_state.items():
                            try:
                                await self.dispatcher.update_client(telegram_id=email, uuid=u, target_nodes=["Russia"])
                            except Exception:
                                pass
                        
                    await asyncio.sleep(self.interval)
                    continue

                if not local_uuids:
                    logger.info("Performing Full Sync. Core state is empty.")
                else:
                    logger.info(f"Delta Sync: {len(to_add_uuids)} to add, {len(to_remove_uuids)} to remove.")

                sem = asyncio.Semaphore(self.concurrency)
                
                # 3. Удаляем старых и измененных (СНАЧАЛА УДАЛЯЕМ)
                if to_remove_uuids:
                    remove_tasks = [self.process_remove(self.local_state[u], sem) for u in to_remove_uuids]
                    await asyncio.gather(*remove_tasks)
                    for u in to_remove_uuids:
                        email = self.local_state.pop(u, None)
                        logger.info(f"[REMOVE] Successfully removed user uuid={u} email={email}")
                        
                # 4. Добавляем новых (ПОТОМ ДОБАВЛЯЕМ)
                if to_add_uuids:
                    add_tasks = [self.process_add(u, db_state[u], sem) for u in to_add_uuids]
                    await asyncio.gather(*add_tasks)
                    for u in to_add_uuids:
                        self.local_state[u] = db_state[u]
                        logger.info(f"[ADD] Successfully added user uuid={u} email={db_state[u]}")

                # 5. Сохраняем в static config.json для защиты от амнезии
                if to_add_uuids or to_remove_uuids:
                    self._persist_clients(db_state)

            except grpc.RpcError as e:
                # 5. Защита от амнезии ядра (Crash Recovery)
                logger.error(f"gRPC connection error: {e.code()} - {e.details()}")
                logger.warning("Xray Core connection issue or restart detected. Resetting local_state for Full Sync on next iteration.")
                self.local_state.clear()
                self._connect()
                
            except Exception as e:
                logger.exception("Unexpected error in sync loop")

            await asyncio.sleep(self.interval)

    def _persist_clients(self, db_state: Dict[str, str]):
        try:
            cfg_path = "/usr/local/etc/xray/config.json"
            if not os.path.exists(cfg_path):
                return
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            users_list = [{"id": u, "flow": "xtls-rprx-vision", "email": str(e)} for u, e in db_state.items()]
            for ib in cfg.get("inbounds", []):
                if ib.get("protocol") == "vless":
                    curr_clients = ib.get("settings", {}).get("clients", [])
                    special_clients = [c for c in curr_clients if str(c.get("email", "")).startswith("tg_temp") or c.get("email") in ["transit_node_ru", "0"]]
                    merged = {c["id"]: dict(c) for c in special_clients}
                    for u in users_list:
                        merged[u["id"]] = dict(u)
                    if ib.get("streamSettings", {}).get("network") in ("ws", "xhttp", "splithttp"):
                        for client in merged.values():
                            client.pop("flow", None)
                    ib["settings"]["clients"] = list(merged.values())
            old_stat = os.stat(cfg_path)
            fd, temp_name = tempfile.mkstemp(prefix=".config-sync-", suffix=".json", dir=os.path.dirname(cfg_path))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, indent=2, ensure_ascii=False)
                    f.write("\n")
                    f.flush()
                    os.fsync(f.fileno())
                    os.fchmod(f.fileno(), old_stat.st_mode & 0o777)
                    os.fchown(f.fileno(), old_stat.st_uid, old_stat.st_gid)
                os.replace(temp_name, cfg_path)
                dir_fd = os.open(os.path.dirname(cfg_path), os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            logger.info(f"[PERSIST] Successfully saved {len(users_list)} active clients to {cfg_path}")
        except Exception as exc:
            logger.warning(f"[PERSIST] Failed to persist clients to config: {exc}")

async def main():
    worker = XraySyncWorker()
    await worker.sync_loop()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    asyncio.run(main())
