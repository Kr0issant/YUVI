import asyncio
import os
import re
import shutil
import time
from typing import Literal, Optional

import discord
from discord import app_commands
from discord.ext import commands

_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")

_SERVICE_FLAGS = {
    "api": "--api",
    "yuvi": "--yuvi",
    "both": "--all",
}


def validate_branch_name(raw_branch: str) -> str:
    """Validate a git branch name against a strict allowlist to prevent injection."""
    branch = (raw_branch or "").strip()
    if not branch:
        raise ValueError("Branch name cannot be empty.")
    if not _BRANCH_RE.match(branch):
        raise ValueError(
            "Invalid branch name. Use only letters, numbers, `.`, `_`, `-`, and `/` (max 100 chars, starting with a letter or digit)."
        )
    if (
        ".." in branch
        or "//" in branch
        or "@{" in branch
        or branch.endswith("/")
        or branch.endswith(".")
        or branch.endswith(".lock")
        or "/." in branch
    ):
        raise ValueError("Invalid branch name format.")
    return branch


def _is_user_allowed(user_id: int) -> bool:
    raw_allowed = os.getenv("DEPLOY_ALLOWED_USER_IDS", "").strip()
    if not raw_allowed:
        return True
    allowed = {part.strip() for part in raw_allowed.split(",") if part.strip()}
    return str(user_id) in allowed


def _truncate_output(text: str, limit: int = 1400) -> str:
    clean = text.strip()
    if len(clean) <= limit:
        return clean
    return "...(truncated)\n" + clean[-limit:]


class DeployCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._deploy_lock = asyncio.Lock()

    @app_commands.command(
        name="deploy",
        description="Deploy updates to Reinforce API and/or YUVI on the VPS (Admin only).",
    )
    @app_commands.describe(
        service="Which service to deploy (default: api)",
        branch="Git branch to pull and deploy (default: main)",
    )
    @app_commands.choices(
        service=[
            app_commands.Choice(name="api (Reinforce API)", value="api"),
            app_commands.Choice(name="yuvi (YUVI Bot)", value="yuvi"),
            app_commands.Choice(name="both (API + YUVI)", value="both"),
        ]
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def deploy(
        self,
        interaction: discord.Interaction,
        service: Literal["api", "yuvi", "both"] = "api",
        branch: str = "main",
    ):
        if not _is_user_allowed(interaction.user.id):
            await interaction.response.send_message(
                "❌ You are not in `DEPLOY_ALLOWED_USER_IDS`.",
                ephemeral=True,
            )
            return

        try:
            clean_branch = validate_branch_name(branch)
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        target_flag = _SERVICE_FLAGS.get(service)
        if not target_flag:
            await interaction.response.send_message("❌ Invalid service option.", ephemeral=True)
            return

        deploy_cmd = os.getenv("DEPLOY_COMMAND", "deploy").strip() or "deploy"
        deploy_path: Optional[str] = shutil.which(deploy_cmd)
        if not deploy_path:
            await interaction.response.send_message(
                f"❌ Deploy executable `{deploy_cmd}` was not found in PATH on the VPS.",
                ephemeral=True,
            )
            return

        if self._deploy_lock.locked():
            await interaction.response.send_message(
                "⏳ Another deployment is already in progress. Please wait.",
                ephemeral=True,
            )
            return

        async with self._deploy_lock:
            if service in ("yuvi", "both"):
                # Replying before spawning avoids losing the interaction when systemd restarts yuvi.service.
                await interaction.response.send_message(
                    f"🚀 Triggering deployment for **{service}** from branch `{clean_branch}`.\n"
                    f"Command: `{deploy_cmd} {target_flag} --branch {clean_branch}`\n"
                    "YUVI will restart shortly if `yuvi.service` is restarted.",
                    ephemeral=True,
                )
                systemd_run_path = shutil.which("systemd-run")
                if systemd_run_path:
                    unit_name = f"yuvi-deploy-{int(time.time())}"
                    proc = await asyncio.create_subprocess_exec(
                        systemd_run_path,
                        "--no-block",
                        f"--unit={unit_name}",
                        deploy_path,
                        target_flag,
                        "--branch",
                        clean_branch,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await proc.wait()
                    return

                log_path = os.getenv("DEPLOY_LOG_FILE", "/tmp/yuvi-deploy.log")
                try:
                    log_file = open(log_path, "ab")
                except OSError:
                    log_file = None
                try:
                    await asyncio.create_subprocess_exec(
                        deploy_path,
                        target_flag,
                        "--branch",
                        clean_branch,
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=log_file if log_file is not None else asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.STDOUT if log_file is not None else asyncio.subprocess.DEVNULL,
                        start_new_session=True,
                    )
                finally:
                    if log_file is not None:
                        log_file.close()
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            proc = await asyncio.create_subprocess_exec(
                deploy_path,
                target_flag,
                "--branch",
                clean_branch,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=180.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                await interaction.followup.send(
                    f"❌ Deployment timed out after 180s for `{service}` (`{clean_branch}`).",
                    ephemeral=True,
                )
                return

            output = (stdout_bytes or b"").decode("utf-8", errors="replace")
            trimmed = _truncate_output(output)
            if proc.returncode == 0:
                await interaction.followup.send(
                    f"✅ Deployed **{service}** from `{clean_branch}`.\n```text\n{trimmed or 'Done.'}\n```",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    f"❌ Deploy failed (exit `{proc.returncode}`) for **{service}** (`{clean_branch}`).\n```text\n{trimmed or 'No output.'}\n```",
                    ephemeral=True,
                )


async def setup(bot: commands.Bot):
    await bot.add_cog(DeployCog(bot))

