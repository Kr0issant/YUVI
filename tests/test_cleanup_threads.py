import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.tickets import TicketsCog
from models.ticket import DiscordMeta, Ticket, TicketCategory, TicketStatus
from utils.ticket_manager import TicketManager


class CleanupThreadsTests(unittest.IsolatedAsyncioTestCase):
    def _make_interaction(self):
        interaction = MagicMock()
        interaction.user = SimpleNamespace(id=12345, __str__=lambda self: "Admin#0001")
        interaction.guild = MagicMock()
        interaction.guild.get_thread = MagicMock(return_value=None)
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_cleanup_threads_deletes_closed_and_handles_missing(self):
        bot = MagicMock()
        bot.add_view = MagicMock()
        cog = TicketsCog(bot)
        interaction = self._make_interaction()

        t1 = Ticket(
            id="tkt_1",
            category=TicketCategory.SUPPORT,
            title="Closed one",
            status=TicketStatus.CLOSED,
            thread_id="1001",
        )
        t2 = Ticket(
            id="tkt_2",
            category=TicketCategory.SPG_REGISTRATION,
            title="Resolved one",
            status=TicketStatus.RESOLVED,
            discord_meta=DiscordMeta(guild_id="1", channel_id="2", thread_id="1002"),
        )
        t3 = Ticket(
            id="tkt_3",
            category=TicketCategory.MISC,
            title="No thread",
            status=TicketStatus.CLOSED,
        )

        thread_1 = MagicMock(spec=discord.Thread)
        thread_1.delete = AsyncMock()
        interaction.guild.get_thread.side_effect = lambda tid: thread_1 if tid == 1001 else None
        bot.get_channel.return_value = None
        bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Unknown Channel"))

        with patch.object(TicketManager, "list_closed_tickets", AsyncMock(return_value=[t1, t2, t3])):
            await cog.cleanup_threads.callback(cog, interaction)

        thread_1.delete.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()
        summary = interaction.followup.send.call_args.args[0]
        self.assertIn("**1** deleted", summary)
        self.assertIn("**1** already gone", summary)
        self.assertIn("**0** failed", summary)

    async def test_cleanup_threads_reports_when_none_found(self):
        bot = MagicMock()
        bot.add_view = MagicMock()
        cog = TicketsCog(bot)
        interaction = self._make_interaction()

        with patch.object(TicketManager, "list_closed_tickets", AsyncMock(return_value=[])):
            await cog.cleanup_threads.callback(cog, interaction)

        interaction.followup.send.assert_awaited_once()
        self.assertIn("No closed or resolved tickets", interaction.followup.send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
