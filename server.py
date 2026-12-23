import os
import asyncio
import secrets
from weakref import WeakValueDictionary
from contextlib import asynccontextmanager
from typing import Optional
from dotenv import load_dotenv

load_dotenv()

import discord
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel, ConfigDict, Field


from utils.firestore_client import get_firestore_client
from utils.ticket_manager import TicketManager
from utils.user_manager import UserManager
from views.ticket_controls import TicketControlView
from yuvi_bot import YuviBot
from utils.auth_links import require_verified_link, verified_uid_for_discord
from utils.discord_queue import DiscordQueueManager, DiscordTask

# Initialize Firestore (lazy/best-effort on import)
try:
    get_firestore_client()
except Exception:
    pass

bot = YuviBot()
discord_queue = DiscordQueueManager(bot)
bot_startup_error: Optional[str] = None
# Keep retries for the same member ordered without retaining idle locks forever.
verification_locks = WeakValueDictionary()

# ==============================================================================
# 🎯 ORIENTATION TOGGLE: Kickoff Role
# Set ENABLE_KICKOFF_ROLE = False after orientation is over to only grant Verified!
# (You can also toggle this via ASSIGN_KICKOFF_ROLE=false in your .env)
# ==============================================================================
ENABLE_KICKOFF_ROLE = True
# ==============================================================================

# ==============================================================================
# 👤 NICKNAME SYNC TOGGLE
# Set ENABLE_NICKNAME_SYNC = False to disable syncing member nicknames to their
# full name in DB. (You can also toggle this via SYNC_NICKNAME_ON_VERIFY=false in .env)
# ==============================================================================
ENABLE_NICKNAME_SYNC = True
# ==============================================================================


class VerifySuccessRequest(BaseModel):
    discord_id: str
    email: str
    name: Optional[str] = None
    secret: Optional[str] = None


class CreateTicketThreadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str = Field(min_length=1)
    category: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=200)
    creator_uid: str = Field(min_length=1)
    fields: dict = Field(default_factory=dict)


class RelayTicketMessageRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ticket_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    sender_uid: str = Field(min_length=1)
    sender_name: Optional[str] = Field(default=None, max_length=200)
    content: str = Field(min_length=1, max_length=4000)
    attachments: list[str] = Field(default_factory=list, max_length=10)


class NotifyAdminTicketRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ticket_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=300)
    category: str = Field(min_length=1, max_length=100)
    description: Optional[str] = Field(default=None, max_length=2000)
    creator_name: Optional[str] = Field(default=None, max_length=200)
    creator_email: Optional[str] = Field(default=None, max_length=200)
    ticket_url: Optional[str] = Field(default=None, max_length=500)


class TicketStatusSyncRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ticket_id: str = Field(min_length=1, max_length=128)
    thread_id: str = Field(min_length=1, max_length=64)
    status: str = Field(min_length=1, max_length=32)
    reason: Optional[str] = Field(default=None, max_length=1000)


class UnlinkDiscordRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    discord_id: str = Field(min_length=5, max_length=25)


def _secret_matches(provided: Optional[str], expected: Optional[str]) -> bool:
    if not provided or not expected:
        return False
    expected_clean = expected.strip()
    if not expected_clean:
        return False
    return secrets.compare_digest(
        provided.encode("utf-8"),
        expected_clean.encode("utf-8"),
    )


def require_internal_secret(provided: Optional[str]) -> None:
    expected = os.getenv("BOT_INTERNAL_SECRET", "").strip()
    if not expected or not _secret_matches(provided, expected):
        raise HTTPException(
            status_code=401, detail="Invalid or missing internal secret"
        )


async def ready_guild():
    if bot_startup_error and not bot.is_ready():
        raise HTTPException(
            status_code=503, detail=f"Discord bot failed to start: {bot_startup_error}"
        )
    if not bot.is_ready():
        try:
            await asyncio.wait_for(bot.wait_until_ready(), timeout=10.0)
        except asyncio.TimeoutError as exc:
            raise HTTPException(
                status_code=503, detail="Discord bot is still starting up"
            ) from exc
    guild_id = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id)) if guild_id and guild_id.isdigit() else None
    if not guild and bot.guilds:
        guild = bot.guilds[0]
    if not guild:
        raise HTTPException(status_code=503, detail="Discord guild is unavailable")
    return guild


async def user_discord_id(uid: str) -> str:
    def load():
        db = get_firestore_client()
        snapshot = db.collection("users").document(uid).get()
        if not snapshot.exists:
            return None
        user = snapshot.to_dict() or {}
        discord_id = str(user.get("discord_id") or "")
        email = user.get("email")
        if not discord_id.isdigit() or user.get("discord_link_version") != 1 or not email:
            return None
        return discord_id if verified_uid_for_discord(db, discord_id) == uid else None

    discord_id = await asyncio.to_thread(load)
    if not discord_id:
        raise HTTPException(
            status_code=409, detail="The ticket creator has no linked Discord account"
        )
    return str(discord_id)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot_startup_error
    bot_startup_error = None
    
    # Startup: Start Discord bot as an asyncio background task
    token = os.getenv("DISCORD_TOKEN")
    if not token or not token.strip():
        bot_startup_error = "DISCORD_TOKEN is missing or empty in environment variables"
        print(f"[Server] ERROR: {bot_startup_error}")
    else:
        async def run_bot():
            global bot_startup_error
            try:
                print("[Server] Starting Discord bot...")
                await bot.start(token.strip())
            except Exception as e:
                bot_startup_error = f"{type(e).__name__}: {e}"
                print(f"[Server] FATAL: Discord bot failed to start: {bot_startup_error}")
                import traceback
                traceback.print_exc()

        bot_task = asyncio.create_task(run_bot())
        print("[Server] Discord bot background task launched.")

    # Start Discord task queue workers
    discord_queue.start()
    
    yield

    # Shutdown: Cleanly drain and stop Discord task queue
    print("[Server] Shutting down Discord task queue...")
    await discord_queue.stop(timeout=5.0)

    # Cleanly close Discord bot
    print("[Server] Shutting down Discord bot...")
    await bot.close()
    if 'bot_task' in locals() and not bot_task.done():
        try:
            await asyncio.wait_for(bot_task, timeout=5.0)
        except asyncio.TimeoutError:
            print("[Server] Bot task shutdown timed out.")
        except Exception as e:
            print(f"[Server] Error during bot shutdown: {e}")


app = FastAPI(
    title="YUVI Bot & Verification Server",
    description="Internal Webhook and API server for Reinforce Club SST Discord Bot",
    version="0.1.0",
    lifespan=lifespan
)

from fastapi.middleware.cors import CORSMiddleware

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Internal-Secret"],
)


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "bot_ready": bot.is_ready(),
        "bot_user": str(bot.user) if bot.user else None,
        "bot_error": bot_startup_error
    }


@app.post("/internal/verify-success")
async def verify_success(
    payload: VerifySuccessRequest,
    x_internal_secret: Optional[str] = Header(None)
):
    """
    Internal endpoint called by the Reinforce backend server when a user
    successfully authenticates with their @sst.scaler.com Google account.
    """
    expected_secret = os.getenv("BOT_INTERNAL_SECRET", "").strip()
    if not expected_secret:
        raise HTTPException(status_code=503, detail="Internal verification is not configured.")
    if not _secret_matches(x_internal_secret, expected_secret):
        raise HTTPException(status_code=401, detail="Invalid internal secret.")
    if not payload.discord_id.isdigit() or not 5 <= len(payload.discord_id) <= 25:
        raise HTTPException(status_code=400, detail="Invalid Discord ID.")
    await asyncio.to_thread(require_verified_link, get_firestore_client(), payload.discord_id, payload.email)

    # 2. Ensure Bot is Ready
    if not bot.is_ready():
        try:
            await asyncio.wait_for(bot.wait_until_ready(), timeout=10.0)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=503, detail="Discord bot is still starting up, please retry shortly.")

    # 3. Locate Target Guild
    guild_id_env = os.getenv("GUILD_ID")
    guild = bot.get_guild(int(guild_id_env)) if (guild_id_env and guild_id_env.isdigit()) else None
    
    if not guild and bot.guilds:
        guild = bot.guilds[0]

    if not guild:
        raise HTTPException(status_code=500, detail="Bot is not in any Discord server / Guild not found.")

    lock = verification_locks.setdefault((guild.id, payload.discord_id), asyncio.Lock())
    async with lock:
        # Proof may have been unlinked while this callback waited behind a retry.
        await asyncio.to_thread(require_verified_link, get_firestore_client(), payload.discord_id, payload.email)
        return await _assign_verified_role(guild, payload)


def _fetch_user_full_name(db, discord_id: str, email: Optional[str] = None) -> Optional[str]:
    """Retrieve full name for a verified user from Firestore."""
    try:
        uid = verified_uid_for_discord(db, discord_id, email)
        if uid:
            doc = db.collection("users").document(uid).get()
            if doc.exists:
                data = doc.to_dict() or {}
                name = data.get("full_name") or data.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
        # Fallback: query users collection directly by discord_id
        clean_id = str(discord_id).strip()
        for stored_id in (clean_id, int(clean_id) if clean_id.isdigit() else clean_id):
            query = db.collection("users").where("discord_id", "==", stored_id)
            for doc in query.stream():
                data = doc.to_dict() or {}
                name = data.get("full_name") or data.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
    except Exception as e:
        print(f"[Server] Note: Could not retrieve full_name from DB: {e}")
    return None


def _sync_discord_social_link(db, discord_id: str, discord_username: str, email: Optional[str] = None) -> None:
    """Save the member's Discord username to social_links.discord in Firestore."""
    clean_username = str(discord_username).strip() if discord_username else ""
    if not clean_username:
        return
    try:
        uid = verified_uid_for_discord(db, discord_id, email)
        if not uid:
            clean_id = str(discord_id).strip()
            for stored_id in (clean_id, int(clean_id) if clean_id.isdigit() else clean_id):
                query = db.collection("users").where("discord_id", "==", stored_id)
                for doc in query.stream():
                    uid = doc.id
                    break
                if uid:
                    break
        if uid:
            doc_ref = db.collection("users").document(uid)
            doc_snap = doc_ref.get()
            if doc_snap.exists:
                data = doc_snap.to_dict() or {}
                social_links = dict(data.get("social_links") or {})
                if social_links.get("discord") != clean_username:
                    social_links["discord"] = clean_username
                    doc_ref.set({"social_links": social_links}, merge=True)
                    print(f"[Server] Synced social_links.discord for {uid} ({discord_id}) to '{clean_username}'")
    except Exception as e:
        print(f"[Server] Note: Could not sync social_links.discord to DB: {e}")


async def _assign_verified_role(guild, payload):
    # 4. Locate Discord Member
    try:
        user_id_int = int(payload.discord_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid discord_id format (must be integer string)")

    # The gateway cache can lag a successful REST role grant. Read fresh roles
    # inside the lock so overlapping callbacks cannot send duplicate welcomes.
    try:
        member = await guild.fetch_member(user_id_int)
    except discord.NotFound:
        raise HTTPException(status_code=404, detail=f"Member {payload.discord_id} not found in Discord server.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch member {payload.discord_id}: {e}")

    # 5. Locate & Assign Verified Member Role & Kickoff Role
    verified_role_id = os.getenv("VERIFIED_ROLE_ID")
    verified_role = None

    if verified_role_id and verified_role_id.strip().isdigit():
        verified_role = guild.get_role(int(verified_role_id.strip()))

    if not verified_role:
        # Fallback to search role by name
        for r in guild.roles:
            if getattr(r, "name", "").lower() in ("verified member", "verified", "member"):
                verified_role = r
                break

    # --- TEMPORARY: Kickoff Role for Orientation ---
    # To disable: set ENABLE_KICKOFF_ROLE = False at top of this file, or ASSIGN_KICKOFF_ROLE=false in .env
    kickoff_role = None
    kickoff_enabled = ENABLE_KICKOFF_ROLE and os.getenv("ASSIGN_KICKOFF_ROLE", "true").lower() in ("true", "1", "yes")

    if kickoff_enabled:
        kickoff_role_id = os.getenv("KICKOFF_ROLE_ID")
        if kickoff_role_id and kickoff_role_id.strip():
            if kickoff_role_id.strip().isdigit():
                kickoff_role = guild.get_role(int(kickoff_role_id.strip()))
            if not kickoff_role:
                for r in guild.roles:
                    if "kickoff" in getattr(r, "name", "").lower():
                        kickoff_role = r
                        break
    # -----------------------------------------------

    target_roles = []
    for r in (verified_role, kickoff_role):
        if r is not None and r not in target_roles:
            target_roles.append(r)

    roles_to_assign = [r for r in target_roles if r not in member.roles]

    role_assigned = False
    role_name = "None (Role not configured in .env)"

    # already_assigned is True if target roles exist and member already has all of them
    already_assigned = len(target_roles) > 0 and len(roles_to_assign) == 0

    if target_roles:
        try:
            if roles_to_assign:
                await member.add_roles(*roles_to_assign, reason=f"Google account verified: {payload.email}")
            role_assigned = True
            role_name = " & ".join(r.name for r in target_roles)
            print(f"[Server] Assigned role(s) '{role_name}' to {member.name} ({member.id})")
        except discord.Forbidden:
            role_names_str = ", ".join(r.name for r in roles_to_assign or target_roles)
            print(f"[Server] ERROR: Missing permissions to assign role(s) '{role_names_str}' to {member.id}")
            raise HTTPException(status_code=500, detail="Bot lacks permission to assign roles (ensure bot role is above verified/kickoff roles in server hierarchy).")
        except Exception as e:
            print(f"[Server] ERROR assigning role: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to assign role: {e}")

    # 5.5. Sync Nickname to Full Name from DB
    nickname_synced = None
    sync_nickname_enabled = ENABLE_NICKNAME_SYNC and os.getenv("SYNC_NICKNAME_ON_VERIFY", "true").lower() in ("true", "1", "yes")
    if sync_nickname_enabled:
        try:
            full_name = await asyncio.to_thread(
                _fetch_user_full_name, get_firestore_client(), payload.discord_id, payload.email
            )
            if not full_name and isinstance(payload.name, str) and payload.name.strip():
                full_name = payload.name.strip()

            if full_name:
                target_nick = full_name.strip()[:32]
                current_nick = getattr(member, "nick", None)
                if current_nick != target_nick:
                    await member.edit(nick=target_nick, reason=f"Google account verified: {payload.email}")
                    nickname_synced = target_nick
                    print(f"[Server] Updated nickname for {member.name} ({member.id}) to '{target_nick}'")
                else:
                    nickname_synced = target_nick
        except discord.Forbidden:
            print(f"[Server] Note: Bot lacks permission to edit nickname for {member.name} ({member.id}) - role hierarchy or server owner.")
        except Exception as e:
            print(f"[Server] Note: Failed to update nickname for {member.name} ({member.id}): {e}")

    # 5.6. Sync Discord Username to Member's Social Links in DB
    discord_username = getattr(member, "name", None)
    discord_user_str = str(discord_username).strip() if isinstance(discord_username, str) and discord_username.strip() else None
    if discord_user_str:
        try:
            await asyncio.to_thread(
                _sync_discord_social_link, get_firestore_client(), payload.discord_id, discord_user_str, payload.email
            )
        except Exception as e:
            print(f"[Server] Note: Failed to sync social links for {member.id}: {e}")

    # Do not claim a role was granted when it is not configured, and avoid
    # repeated DMs when a request is retried after a network failure.
    if not role_assigned or already_assigned:
        return {
            "success": True,
            "discord_id": payload.discord_id,
            "discord_username": discord_user_str,
            "role_assigned": role_assigned,
            "role_granted": role_name if role_assigned else None,
            "nickname_synced": nickname_synced
        }

    # 6. Send Direct Message Confirmation (Queued via DiscordQueueManager)
    try:
        roles_formatted = " and ".join(f"**{r.name}**" for r in target_roles)
        role_plural = "s" if len(target_roles) > 1 else ""
        embed = discord.Embed(
            title="🎉 Welcome to Reinforce Club SST!",
            description=(
                f"Hello {member.mention}!\n\n"
                f"Your Google account (**`{payload.email}`**) has been successfully verified.\n"
                f"You have been granted the {roles_formatted} role{role_plural} on Discord.\n\n"
                f"You now have access to member discussion channels, showcase forums, and Student Project Groups (SPGs)!"
            ),
            color=0x57F287
        )
        embed.set_footer(text="Reinforce Club SST • Verification System", icon_url=guild.icon.url if guild.icon else None)
        await discord_queue.enqueue(DiscordTask(
            task_type="direct_message",
            payload={"member": member, "embed": embed},
            dedup_key=f"welcome_dm_{member.id}"
        ))
    except Exception as e:
        print(f"[Server] Note: Could not enqueue DM for user {member.id}: {e}")

    return {
        "success": True,
        "discord_id": payload.discord_id,
        "discord_username": discord_user_str,
        "email": payload.email,
        "role_granted": role_name,
        "role_assigned": role_assigned,
        "nickname_synced": nickname_synced
    }


@app.post("/tickets/create-thread")
@app.post("/internal/tickets/create-thread")
@app.post("/internal/tickets/thread-create")
async def create_ticket_thread(
    payload: CreateTicketThreadRequest,
    x_internal_secret: Optional[str] = Header(None, alias="X-Internal-Secret"),
):
    """Create one private Discord thread for a dashboard ticket."""
    require_internal_secret(x_internal_secret)

    reservation = await TicketManager.reserve_thread_creation(payload.ticket_id)
    if reservation["status"] == "missing":
        raise HTTPException(status_code=404, detail="Ticket was not found")
    if reservation["status"] == "busy":
        raise HTTPException(
            status_code=409, detail="Discord thread creation is already in progress"
        )
    if reservation["status"] == "existing":
        meta = reservation["discord_meta"]
        meta["thread_url"] = (
            f"https://discord.com/channels/{meta['guild_id']}/{meta['thread_id']}"
        )
        return {"success": True, "discord_meta": meta, "existing": True}

    try:
        return await _finish_ticket_thread(payload, reservation)
    except Exception:
        try:
            await TicketManager.release_thread_creation(payload.ticket_id)
        except Exception as release_error:
            print(f"[Server] Could not release ticket thread reservation: {release_error}")
        raise


async def _finish_ticket_thread(payload, reservation):
    guild = await ready_guild()
    discord_id = await user_discord_id(payload.creator_uid)
    member = guild.get_member(int(discord_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(discord_id))
        except discord.NotFound as exc:
            raise HTTPException(
                status_code=404, detail="Linked Discord member was not found"
            ) from exc

    channel_id = os.getenv("TICKETS_CHANNEL_ID")
    channel = (
        guild.get_channel(int(channel_id))
        if channel_id and channel_id.isdigit()
        else None
    )
    if channel is None or not hasattr(channel, "create_thread"):
        raise HTTPException(
            status_code=503, detail="TICKETS_CHANNEL_ID is not a usable text channel"
        )

    safe_category = "".join(
        char for char in payload.category.lower() if char.isalnum() or char == "-"
    )[:20]
    thread_name = f"{safe_category or 'ticket'}-{payload.ticket_id[-8:]}"[:100]
    thread = None
    if reservation["status"] == "resume":
        thread_id = (reservation.get("discord_meta") or {}).get("thread_id")
        if thread_id:
            thread = bot.get_channel(int(thread_id))
            if thread is None:
                try:
                    thread = await bot.fetch_channel(int(thread_id))
                except discord.NotFound:
                    thread = None
    if thread is None:
        thread = next(
            (
                candidate
                for candidate in getattr(channel, "threads", [])
                if candidate.name == thread_name
            ),
            None,
        )
    if thread is None:
        thread = await channel.create_thread(
            name=thread_name,
            auto_archive_duration=10080,
            type=discord.ChannelType.private_thread,
            reason=f"Dashboard ticket {payload.ticket_id}",
        )

    partial_meta = {
        "guild_id": str(guild.id),
        "channel_id": str(channel.id),
        "thread_id": str(thread.id),
        "thread_url": f"https://discord.com/channels/{guild.id}/{thread.id}",
    }
    await TicketManager.update_ticket(
        payload.ticket_id,
        {
            "discord_meta": partial_meta,
            "thread_id": str(thread.id),
            "guild_id": str(guild.id),
            "discord_thread_state": "created",
        },
    )
    await thread.add_user(member)
    embed = discord.Embed(
        title=payload.title,
        description=f"Dashboard ticket `{payload.ticket_id}`\nCreated by {member.mention}",
        color=0xE5B731,
    )
    for key, value in list(payload.fields.items())[:25]:
        embed.add_field(name=str(key)[:256], value=str(value)[:1024], inline=False)
    control_message = await thread.send(embed=embed, view=TicketControlView())

    meta = {
        "guild_id": str(guild.id),
        "channel_id": str(channel.id),
        "thread_id": str(thread.id),
        "control_message_id": str(control_message.id),
        "thread_url": f"https://discord.com/channels/{guild.id}/{thread.id}",
    }
    await TicketManager.update_ticket(
        payload.ticket_id,
        {
            "discord_meta": meta,
            "thread_id": str(thread.id),
            "guild_id": str(guild.id),
            "discord_thread_state": "ready",
        },
    )
    return {"success": True, "discord_meta": meta, "existing": False}


@app.post("/tickets/relay-message")
@app.post("/internal/tickets/relay-message")
@app.post("/internal/tickets/message-out")
async def relay_ticket_message(
    payload: RelayTicketMessageRequest,
    x_internal_secret: Optional[str] = Header(None, alias="X-Internal-Secret"),
):
    """Relay a dashboard-authored message into its linked Discord thread."""
    require_internal_secret(x_internal_secret)
    print(f"[Server] Received relay request for ticket {payload.ticket_id} to thread {payload.thread_id}")
    ticket = await TicketManager.get_ticket(payload.ticket_id)
    linked_thread_id = None
    if ticket:
        linked_thread_id = ticket.thread_id or (
            ticket.discord_meta.thread_id if ticket.discord_meta else None
        )
    if not ticket or str(linked_thread_id) != payload.thread_id:
        print(f"[Server] Relay rejected: ticket={bool(ticket)}, linked_thread_id={linked_thread_id}, payload_thread_id={payload.thread_id}")
        raise HTTPException(
            status_code=409, detail="Ticket is not linked to that Discord thread"
        )

    if not payload.thread_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid Discord thread ID")
    channel = bot.get_channel(int(payload.thread_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(payload.thread_id))
        except discord.NotFound as exc:
            raise HTTPException(
                status_code=404, detail="Discord ticket thread was not found"
            ) from exc
    attachment_lines = "\n".join(payload.attachments)
    sender_display = payload.sender_name or payload.sender_uid
    content = f"**Dashboard message from {sender_display}**\n{payload.content}"
    if attachment_lines:
        content = f"{content}\n{attachment_lines}"
    messages = [
        await channel.send(
            content[index : index + 1900], allowed_mentions=discord.AllowedMentions.none()
        )
        for index in range(0, len(content), 1900)
    ]
    print(f"[Server] Relayed message to Discord thread {payload.thread_id} ({len(messages)} parts sent)")
    return {
        "success": True,
        "discord_message_id": str(messages[-1].id),
        "discord_message_ids": [str(message.id) for message in messages],
    }


@app.post("/tickets/notify-admin")
@app.post("/internal/tickets/notify-admin")
async def notify_admin_ticket(
    payload: NotifyAdminTicketRequest,
    x_internal_secret: Optional[str] = Header(None, alias="X-Internal-Secret"),
):
    """Post a new-ticket alert to the configured Discord admin notifications channel."""
    require_internal_secret(x_internal_secret)

    channel_id = (os.getenv("ADMIN_NOTIFICATIONS_CHANNEL_ID") or "").strip()
    if not channel_id:
        return {
            "success": True,
            "skipped": True,
            "reason": "ADMIN_NOTIFICATIONS_CHANNEL_ID not configured",
        }
    if not channel_id.isdigit():
        raise HTTPException(
            status_code=503,
            detail="ADMIN_NOTIFICATIONS_CHANNEL_ID is not a valid channel ID",
        )

    channel = bot.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="ADMIN_NOTIFICATIONS_CHANNEL_ID is not a usable text channel",
            ) from exc
    if not hasattr(channel, "send"):
        raise HTTPException(
            status_code=503,
            detail="ADMIN_NOTIFICATIONS_CHANNEL_ID is not a usable text channel",
        )

    raw_desc = (payload.description or "").strip()
    short_desc = raw_desc[:300] + ("…" if len(raw_desc) > 300 else "") if raw_desc else "No description provided."
    ticket_url = (payload.ticket_url or "").strip()
    if not (ticket_url.startswith("https://") or ticket_url.startswith("http://")):
        ticket_url = ""

    embed = discord.Embed(
        title=f"🎫 New Ticket: {payload.title[:200]}",
        description=short_desc,
        url=ticket_url or None,
        color=0xE5B731,
    )
    embed.add_field(name="Category", value=f"`{payload.category}`", inline=True)
    embed.add_field(name="Ticket ID", value=f"`{payload.ticket_id}`", inline=True)

    submitter_parts = [p for p in (payload.creator_name, payload.creator_email) if p]
    if submitter_parts:
        embed.add_field(name="Submitted By", value=" · ".join(submitter_parts)[:256], inline=False)
    if ticket_url:
        embed.add_field(name="Dashboard", value=f"[Open Ticket]({ticket_url})", inline=False)

    sent = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    return {
        "success": True,
        "skipped": False,
        "discord_message_id": str(sent.id),
    }


@app.post("/tickets/status-sync")
@app.post("/internal/tickets/status-sync")
async def sync_ticket_status(
    payload: TicketStatusSyncRequest,
    x_internal_secret: Optional[str] = Header(None, alias="X-Internal-Secret"),
):
    """Sync ticket close/resolve/reopen from Dashboard to the linked Discord thread."""
    require_internal_secret(x_internal_secret)
    if not payload.thread_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid Discord thread ID")

    guild = await ready_guild()
    channel = guild.get_thread(int(payload.thread_id)) or bot.get_channel(int(payload.thread_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(payload.thread_id))
        except discord.NotFound:
            return {"success": True, "skipped": True, "reason": "Thread not found"}
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Failed to fetch thread: {exc}") from exc

    if not isinstance(channel, discord.Thread):
        return {"success": True, "skipped": True, "reason": "Channel is not a thread"}

    normalized_status = payload.status.strip().lower()
    if normalized_status in ("closed", "resolved"):
        try:
            if channel.archived:
                await channel.edit(archived=False)
            reason_line = f"\n**Reason:** {payload.reason}" if payload.reason else ""
            label = "Resolved" if normalized_status == "resolved" else "Closed"
            await channel.send(f"🔒 **Ticket {label} via Dashboard.**{reason_line}")
        except Exception:
            pass
        await channel.edit(archived=True, locked=True)
        return {"success": True, "action": "archived_and_locked"}
    elif normalized_status in ("open", "in_progress"):
        await channel.edit(archived=False, locked=False)
        try:
            await channel.send("🔓 **Ticket reopened via Dashboard.**")
        except Exception:
            pass
        return {"success": True, "action": "unarchived_and_unlocked"}

    return {"success": True, "skipped": True, "reason": f"No thread action for status={normalized_status}"}


@app.post("/internal/unlink-discord")
async def internal_unlink_discord(
    payload: UnlinkDiscordRequest,
    x_internal_secret: Optional[str] = Header(None, alias="X-Internal-Secret"),
):
    """Strip Verified and Kickoff Discord roles when a member unlinks on the Dashboard."""
    require_internal_secret(x_internal_secret)
    if not payload.discord_id.isdigit():
        raise HTTPException(status_code=400, detail="Invalid Discord ID")

    guild = await ready_guild()
    member = guild.get_member(int(payload.discord_id))
    if member is None:
        try:
            member = await guild.fetch_member(int(payload.discord_id))
        except discord.NotFound:
            return {"success": True, "removed_roles": [], "note": "Member not in guild"}

    removed_roles = []
    for env_key in ("VERIFIED_ROLE_ID", "KICKOFF_ROLE_ID"):
        role_id_str = (os.getenv(env_key) or "").strip()
        if role_id_str.isdigit():
            role = guild.get_role(int(role_id_str))
            if role and role in member.roles:
                try:
                    await member.remove_roles(role, reason="Member unlinked Discord on Dashboard")
                    removed_roles.append(role.name)
                except Exception as exc:
                    print(f"[Server] Failed to remove role {role.name} from {payload.discord_id}: {exc}")

    return {"success": True, "discord_id": payload.discord_id, "removed_roles": removed_roles}
