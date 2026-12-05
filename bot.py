import discord
from discord.ext import commands
import os
import time
import hmac
import hashlib
from dotenv import load_dotenv
import asyncio
import aiohttp
from aiohttp import web

load_dotenv()

TOKEN = os.getenv('DISCORD_TOKEN')
TEST_GUILD_ID = os.getenv('TEST_GUILD_ID')
PORT = int(os.getenv('PORT', 8080))
NODE_NAME = os.getenv('BOT_NODE', 'cloud').strip().lower()
CLOUD_URL = os.getenv('CLOUD_URL', '').strip().rstrip('/')
CLUSTER_DB_SYNC = os.getenv('CLUSTER_DB_SYNC', 'false').strip().lower() in ('1', 'true', 'yes', 'on')
CLUSTER_POLL_INTERVAL = max(10, int(os.getenv('CLUSTER_POLL_INTERVAL', 30)))
CLUSTER_HEARTBEAT_TIMEOUT = max(20, int(os.getenv('CLUSTER_HEARTBEAT_TIMEOUT', 45)))

_web_server_started = False
_laptop_last_seen = None  # time.monotonic() timestamp from HTTP heartbeat
_cluster_wake_event = None  # asyncio.Event to wake standby immediately on release


def get_cluster_auth_token() -> str:
    secret = os.getenv('CLUSTER_SECRET') or f"sargam-cluster:{TOKEN or ''}"
    return hashlib.sha256(secret.encode('utf-8')).hexdigest()


def is_laptop_active_http(timeout_seconds: int = CLUSTER_HEARTBEAT_TIMEOUT) -> bool:
    if _laptop_last_seen is None:
        return False
    return (time.monotonic() - _laptop_last_seen) < timeout_seconds


def _is_authorized_cluster_request(request: web.Request) -> bool:
    provided = request.headers.get('X-Cluster-Token', '')
    expected = get_cluster_auth_token()
    return bool(provided) and hmac.compare_digest(provided, expected)


async def handle_healthcheck(request):
    node_info = "Laptop (Local Home Wi-Fi)" if NODE_NAME == 'laptop' else "Cloud (Render)"
    return web.Response(text=f"Discord Music Bot is online and running! Node: {node_info}")


async def handle_cluster_heartbeat(request: web.Request):
    global _laptop_last_seen
    if not _is_authorized_cluster_request(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    _laptop_last_seen = time.monotonic()
    if _cluster_wake_event is not None:
        _cluster_wake_event.set()
    return web.json_response({'status': 'ok', 'mode': 'standby'})


async def handle_cluster_release(request: web.Request):
    global _laptop_last_seen
    if not _is_authorized_cluster_request(request):
        return web.json_response({'error': 'Unauthorized'}, status=401)
    _laptop_last_seen = None
    if _cluster_wake_event is not None:
        _cluster_wake_event.set()
    return web.json_response({'status': 'ok', 'mode': 'released'})


async def start_web_server():
    app = web.Application()
    app.router.add_get('/', handle_healthcheck)
    app.router.add_get('/health', handle_healthcheck)
    app.router.add_post('/cluster/heartbeat', handle_cluster_heartbeat)
    app.router.add_post('/cluster/release', handle_cluster_release)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    print(f"Health check web server running on port {PORT}")

async def ensure_web_server_started():
    global _web_server_started
    if not _web_server_started:
        try:
            await start_web_server()
            _web_server_started = True
        except Exception as e:
            print(f"[Web Server Notice] Port {PORT} status: {e}")

class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        
        super().__init__(
            command_prefix=commands.when_mentioned_or('!'), 
            intents=intents,
            help_command=None
        )

    async def setup_hook(self):
        # Initialize database
        from utils.database import db
        await db.init_db()

        # Load extensions
        await self.load_extension('cogs.music')
        print("Loaded extension: cogs.music")
        await self.load_extension('cogs.joinsound')
        print("Loaded extension: cogs.joinsound")
        await self.load_extension('cogs.soundboard')
        print("Loaded extension: cogs.soundboard")

        # Sync slash commands
        if TEST_GUILD_ID:
            guild = discord.Object(id=int(TEST_GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"Synced slash commands to test guild {TEST_GUILD_ID}")
        else:
            await self.tree.sync()
            print("Synced slash commands globally")

    async def on_ready(self):
        node_display = "LAPTOP (Direct Wi-Fi - No Proxies)" if NODE_NAME == 'laptop' else "CLOUD (Render 24/7)"
        print(f'Logged in as {self.user} (ID: {self.user.id}) [{node_display}]')
        print('------')


async def _send_cloud_signal(session: aiohttp.ClientSession, endpoint: str):
    if not CLOUD_URL:
        return
    url = f"{CLOUD_URL}/cluster/{endpoint}"
    headers = {'X-Cluster-Token': get_cluster_auth_token()}
    try:
        async with session.post(url, headers=headers, timeout=aiohttp.ClientTimeout(total=25)) as resp:
            if resp.status >= 400:
                print(f"[Cluster HTTP Warning] {endpoint} returned {resp.status}", flush=True)
    except Exception as e:
        print(f"[Cluster HTTP Warning] Could not reach {url}: {e}", flush=True)


async def _is_laptop_active(db) -> bool:
    if is_laptop_active_http(CLUSTER_HEARTBEAT_TIMEOUT):
        return True
    if CLUSTER_DB_SYNC:
        return await db.is_node_active('laptop', timeout_seconds=CLUSTER_HEARTBEAT_TIMEOUT)
    return False


async def run_laptop_node():
    from utils.database import db
    await db.init_db()

    heartbeat_interval = 15 if CLOUD_URL else CLUSTER_POLL_INTERVAL
    http_session = aiohttp.ClientSession() if CLOUD_URL else None

    if CLOUD_URL:
        print(f"[Cluster] Announcing Laptop node via HTTP to {CLOUD_URL} (0 DB queries)...", flush=True)
        await _send_cloud_signal(http_session, 'heartbeat')
    if CLUSTER_DB_SYNC:
        print("[Cluster] Announcing Laptop node to database...", flush=True)
        await db.update_heartbeat('laptop')
    if not CLOUD_URL and not CLUSTER_DB_SYNC:
        print("[Cluster WARNING] CLOUD_URL is not set in .env! Render will NOT enter standby.", flush=True)
        print("[Cluster WARNING] Running both Laptop and Render with the same bot token will break Discord voice!", flush=True)

    if CLOUD_URL or CLUSTER_DB_SYNC:
        print("[Cluster] Waiting 3 seconds for Cloud (Render) instance to yield connection...", flush=True)
        await asyncio.sleep(3)

    bot = MusicBot()
    heartbeat_running = bool(CLOUD_URL or CLUSTER_DB_SYNC)

    async def heartbeat_loop():
        while heartbeat_running:
            try:
                if CLOUD_URL and http_session:
                    await _send_cloud_signal(http_session, 'heartbeat')
                if CLUSTER_DB_SYNC:
                    await db.update_heartbeat('laptop')
            except Exception as e:
                print(f"[Cluster Heartbeat Warning] {e}", flush=True)
            await asyncio.sleep(heartbeat_interval)

    hb_task = asyncio.create_task(heartbeat_loop()) if heartbeat_running else None

    try:
        await bot.start(TOKEN)
    finally:
        heartbeat_running = False
        if hb_task:
            hb_task.cancel()
        if CLOUD_URL and http_session:
            print("[Cluster] Releasing Cloud (Render) standby via HTTP...", flush=True)
            await _send_cloud_signal(http_session, 'release')
            await http_session.close()
        if CLUSTER_DB_SYNC:
            print("[Cluster] Clearing Laptop heartbeat from database...", flush=True)
            try:
                await db.clear_heartbeat('laptop')
            except Exception:
                pass
        if not bot.is_closed():
            await bot.close()
        print("[Cluster] Laptop shut down cleanly.", flush=True)


async def run_cloud_node():
    global _cluster_wake_event
    from utils.database import db

    _cluster_wake_event = asyncio.Event()

    # 1. Start web server for Render health checks & HTTP cluster handover
    await ensure_web_server_started()

    # 2. Init DB
    await db.init_db()
    sync_mode = f"HTTP + DB (every {CLUSTER_POLL_INTERVAL}s)" if CLUSTER_DB_SYNC else "HTTP-only (0 background DB queries)"
    print(f"[Cluster] Cloud (Render) supervisor active. Handover mode: {sync_mode}.", flush=True)

    while True:
        # Check if laptop is currently active
        if await _is_laptop_active(db):
            print("[Cluster] Laptop is currently ACTIVE. Render entering STANDBY mode...", flush=True)
            inactive_count = 0
            while True:
                _cluster_wake_event.clear()
                try:
                    await asyncio.wait_for(_cluster_wake_event.wait(), timeout=CLUSTER_POLL_INTERVAL)
                except asyncio.TimeoutError:
                    pass
                active = await _is_laptop_active(db)
                if not active:
                    # If HTTP release cleared _laptop_last_seen explicitly and DB sync is off, resume immediately
                    if not CLUSTER_DB_SYNC and _laptop_last_seen is None:
                        print("[Cluster] Laptop released standby. Render taking over Discord bot...", flush=True)
                        break
                    inactive_count += 1
                    if inactive_count >= 2:
                        print("[Cluster] Laptop confirmed OFFLINE. Render taking over Discord bot...", flush=True)
                        break
                else:
                    inactive_count = 0

        bot = MusicBot()
        bot_task = asyncio.create_task(bot.start(TOKEN))

        while not bot_task.done():
            if await _is_laptop_active(db):
                print("[Cluster] Laptop became ACTIVE! Render yielding Discord connection...", flush=True)
                await bot.close()
                break

            _cluster_wake_event.clear()
            if await _is_laptop_active(db):
                continue

            wake_coro = (
                asyncio.wait_for(_cluster_wake_event.wait(), timeout=CLUSTER_POLL_INTERVAL)
                if CLUSTER_DB_SYNC
                else _cluster_wake_event.wait()
            )
            wake_task = asyncio.create_task(wake_coro)
            done, _ = await asyncio.wait(
                {bot_task, wake_task},
                return_when=asyncio.FIRST_COMPLETED
            )
            if not wake_task.done():
                wake_task.cancel()
                try:
                    await wake_task
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
            else:
                try:
                    await wake_task
                except asyncio.TimeoutError:
                    pass

        try:
            await bot_task
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[Cluster Supervisor] Bot session ended: {e}", flush=True)

        await asyncio.sleep(2)


async def main():
    if not TOKEN or TOKEN == "your_bot_token_here":
        print("Error: DISCORD_TOKEN is not set. Please configure your .env file.")
        return

    if NODE_NAME == 'laptop':
        await run_laptop_node()
    else:
        await run_cloud_node()

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBot process terminated by user.")


