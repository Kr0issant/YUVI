import asyncio
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from utils.firestore_client import get_firestore_client
from utils.user_manager import UserManager

CONTRIBUTIONS_COLLECTION = "contributions"
USERS_COLLECTION = "users"
TOP_LIMIT = 20
SCAN_LIMIT = 5000


def _compute_ranked_totals(db: Any, scan_limit: int = SCAN_LIMIT) -> List[Tuple[str, int, int]]:
    """Return [(uid, total_points, contribution_count)] sorted by points desc, count desc, uid asc."""
    query = (
        db.collection(CONTRIBUTIONS_COLLECTION)
        .where("status", "==", "approved")
        .limit(scan_limit)
    )
    totals: Dict[str, List[int]] = {}
    for snapshot in query.stream():
        data = snapshot.to_dict() or {}
        user_id = data.get("user_id")
        points = data.get("points")
        if not isinstance(user_id, str) or not isinstance(points, int):
            continue
        running = totals.setdefault(user_id, [0, 0])
        running[0] += points
        running[1] += 1

    ranked = sorted(
        totals.items(),
        key=lambda item: (-item[1][0], -item[1][1], item[0]),
    )
    return [(uid, pts, cnt) for uid, (pts, cnt) in ranked]


def _resolve_user_names(db: Any, uids: List[str]) -> Dict[str, str]:
    """Resolve canonical users/{uid}.full_name for the requested UIDs."""
    names: Dict[str, str] = {}
    unique_uids = [uid for uid in dict.fromkeys(uids) if uid]
    if not unique_uids:
        return names

    refs = [db.collection(USERS_COLLECTION).document(uid) for uid in unique_uids]
    try:
        snaps = db.get_all(refs)
        for snap in snaps:
            if snap.exists:
                data = snap.to_dict() or {}
                full_name = str(data.get("full_name") or "").strip()
                if full_name:
                    names[snap.id] = full_name
    except Exception:
        for uid in unique_uids:
            snap = db.collection(USERS_COLLECTION).document(uid).get()
            if snap.exists:
                data = snap.to_dict() or {}
                full_name = str(data.get("full_name") or "").strip()
                if full_name:
                    names[uid] = full_name
    return names


def build_leaderboard_lines(
    ranked: List[Tuple[str, int, int]],
    names: Dict[str, str],
    caller_uid: Optional[str] = None,
    caller_name: Optional[str] = None,
    top_limit: int = TOP_LIMIT,
) -> List[str]:
    """Format top N leaderboard lines plus highlighted caller row (appended if rank > N)."""
    lines: List[str] = []
    caller_rank: Optional[int] = None
    caller_points = 0

    for idx, (uid, pts, _cnt) in enumerate(ranked, start=1):
        if caller_uid and uid == caller_uid:
            caller_rank = idx
            caller_points = pts
        if idx <= top_limit:
            display_name = names.get(uid) or uid
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"`#{idx:<2}`")
            if caller_uid and uid == caller_uid:
                lines.append(f"👉 {medal} **{display_name}** — **{pts} pts** *(You)*")
            else:
                lines.append(f"{medal} {display_name} — **{pts} pts**")

    if caller_uid and (caller_rank is None or caller_rank > top_limit):
        display_rank = caller_rank if caller_rank is not None else len(ranked) + 1
        display_name = names.get(caller_uid) or caller_name or caller_uid
        if lines:
            lines.append("···")
        lines.append(f"👉 `#{display_rank}` **{display_name}** — **{caller_points} pts** *(You)*")

    return lines


class LeaderboardCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="leaderboard",
        description="View the Reinforce Club merit leaderboard (Top 20).",
    )
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction):
        await interaction.response.defer()

        caller_task = UserManager.get_user(str(interaction.user.id))

        def _load_board():
            db = get_firestore_client()
            ranked = _compute_ranked_totals(db)
            return db, ranked

        caller, (db, ranked) = await asyncio.gather(
            caller_task,
            asyncio.to_thread(_load_board),
        )

        caller_uid = caller.get("doc_id") if caller else None
        caller_name = caller.get("full_name") if caller else None

        target_uids = [uid for uid, _pts, _cnt in ranked[:TOP_LIMIT]]
        if caller_uid and caller_uid not in target_uids:
            target_uids.append(caller_uid)

        names = await asyncio.to_thread(_resolve_user_names, db, target_uids)
        lines = build_leaderboard_lines(
            ranked=ranked,
            names=names,
            caller_uid=caller_uid,
            caller_name=caller_name,
            top_limit=TOP_LIMIT,
        )

        embed = discord.Embed(
            title="🏆 Reinforce Club Leaderboard",
            description="\n".join(lines) if lines else "No approved merit points recorded yet.",
            color=0xE5B731,
        )
        footer_text = f"Top {min(len(ranked), TOP_LIMIT)} contributors"
        if caller_uid:
            footer_text += " • Your rank is highlighted"
        else:
            footer_text += " • Run /auth to link your account and see your rank"
        embed.set_footer(text=footer_text)

        await interaction.followup.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(LeaderboardCog(bot))
