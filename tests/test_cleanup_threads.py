import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.tickets import TicketsCog
from models.ticket import Ticket, TicketCategory, TicketStatus
from utils.ticket_manager import TicketManager


async def _async_iter(items):
    for item in items:
        yield item


class CleanupThreadsTests(unittest.IsolatedAsyncioTestCase):
    def _make_interaction(self):
        interaction = MagicMock()
        interaction.user = SimpleNamespace(id=12345, __str__=lambda self: "Admin#0001")
        interaction.guild = MagicMock()
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_cleanup_threads_scans_channel_threads_and_deletes_closed(self):
        bot = MagicMock()
        bot.add_view = MagicMock()
        cog = TicketsCog(bot)
        interaction = self._make_interaction()

        closed_thread = MagicMock(spec=discord.Thread)
        closed_thread.id = 1001
        closed_thread.delete = AsyncMock()

        open_thread = MagicMock(spec=discord.Thread)
        open_thread.id = 1002
        open_thread.delete = AsyncMock()

        unlinked_thread = MagicMock(spec=discord.Thread)
        unlinked_thread.id = 1003
        unlinked_thread.delete = AsyncMock()

        tickets_channel = MagicMock(spec=discord.TextChannel)
        tickets_channel.threads = [open_thread]
        tickets_channel.archived_threads = MagicMock(
            side_effect=lambda limit=None, private=True: _async_iter(
                [closed_thread] if private else [unlinked_thread]
            )
        )
        interaction.guild.get_channel.return_value = tickets_channel

        async def _lookup(tid: str):
            if tid == "1001":
                return Ticket(id="tkt_1", category=TicketCategory.SUPPORT, title="Closed", status=TicketStatus.CLOSED)
            if tid == "1002":
                return Ticket(id="tkt_2", category=TicketCategory.SUPPORT, title="Open", status=TicketStatus.OPEN)
            return None

        with (
            patch.dict(os.environ, {"TICKETS_CHANNEL_ID": "888888"}),
            patch.object(TicketManager, "get_ticket_by_thread_id", side_effect=_lookup),
        ):
            await cog.cleanup_threads.callback(cog, interaction)

        closed_thread.delete.assert_awaited_once()
        open_thread.delete.assert_not_awaited()
        unlinked_thread.delete.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
        summary = interaction.followup.send.call_args.args[0]
        self.assertIn("**1** closed deleted", summary)
        self.assertIn("**1** active kept", summary)
        self.assertIn("**1** unlinked", summary)
        self.assertIn("**0** failed", summary)

    async def test_cleanup_threads_reports_when_no_threads_exist(self):
        bot = MagicMock()
        bot.add_view = MagicMock()
        cog = TicketsCog(bot)
        interaction = self._make_interaction()

        tickets_channel = MagicMock(spec=discord.TextChannel)
        tickets_channel.threads = []
        tickets_channel.archived_threads = MagicMock(side_effect=lambda limit=None, private=True: _async_iter([]))
        interaction.guild.get_channel.return_value = tickets_channel

        with patch.dict(os.environ, {"TICKETS_CHANNEL_ID": "888888"}):
            await cog.cleanup_threads.callback(cog, interaction)

        interaction.followup.send.assert_awaited_once()
        self.assertIn("No threads found", interaction.followup.send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
