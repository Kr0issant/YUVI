import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.leaderboard import LeaderboardCog, build_leaderboard_lines
from utils.user_manager import UserManager


class FakeDoc:
    def __init__(self, doc_id, data, exists=True):
        self.id = doc_id
        self._data = data
        self.exists = exists

    def to_dict(self):
        return dict(self._data)


class FakeCollection:
    def __init__(self, docs):
        self._docs = docs

    def where(self, *_args, **_kwargs):
        return self

    def limit(self, _count):
        return self

    def stream(self):
        return [d for d in self._docs if d.exists]

    def document(self, doc_id):
        for d in self._docs:
            if d.id == doc_id:
                return SimpleNamespace(get=lambda d=d: d)
        return SimpleNamespace(get=lambda: FakeDoc(doc_id, {}, exists=False))


class FakeDB:
    def __init__(self, contributions, users):
        self._collections = {
            "contributions": FakeCollection(contributions),
            "users": FakeCollection(users),
        }

    def collection(self, name):
        return self._collections[name]

    def get_all(self, refs):
        return [r.get() for r in refs]


class LeaderboardCogTests(unittest.IsolatedAsyncioTestCase):
    def _make_interaction(self, user_id: int = 999):
        interaction = MagicMock()
        interaction.user = SimpleNamespace(id=user_id)
        interaction.response = MagicMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    def test_build_leaderboard_lines_highlights_top20_caller(self):
        ranked = [(f"uid_{i}", 100 - i, 1) for i in range(1, 26)]
        names = {f"uid_{i}": f"Student {i}" for i in range(1, 26)}

        lines = build_leaderboard_lines(ranked, names, caller_uid="uid_3", top_limit=20)
        self.assertEqual(len(lines), 20)
        self.assertIn("👉 🥉 **Student 3** — **97 pts** *(You)*", lines[2])

    def test_build_leaderboard_lines_appends_caller_ranked_above_20(self):
        ranked = [(f"uid_{i}", 100 - i, 1) for i in range(1, 26)]
        names = {f"uid_{i}": f"Student {i}" for i in range(1, 26)}

        lines = build_leaderboard_lines(ranked, names, caller_uid="uid_23", top_limit=20)
        # 20 top rows + "..." separator + caller row
        self.assertEqual(len(lines), 22)
        self.assertEqual(lines[20], "···")
        self.assertEqual(lines[21], "👉 `#23` **Student 23** — **77 pts** *(You)*")

    async def test_leaderboard_command_works_for_linked_and_unlinked_users(self):
        contributions = [
            FakeDoc(f"c_{i}", {"user_id": f"uid_{i}", "status": "approved", "points": 100 - i})
            for i in range(1, 23)
        ]
        users = [FakeDoc(f"uid_{i}", {"full_name": f"User {i}"}) for i in range(1, 23)]
        db = FakeDB(contributions, users)

        cog = LeaderboardCog(MagicMock())
        interaction = self._make_interaction()

        with (
            patch("cogs.leaderboard.get_firestore_client", return_value=db),
            patch.object(
                UserManager,
                "get_user",
                AsyncMock(return_value={"doc_id": "uid_22", "full_name": "User 22"}),
            ),
        ):
            await cog.leaderboard.callback(cog, interaction)

        interaction.followup.send.assert_awaited_once()
        embed = interaction.followup.send.call_args.kwargs["embed"]
        self.assertIn("User 1", embed.description)
        self.assertIn("User 20", embed.description)
        self.assertNotIn("User 21", embed.description)
        self.assertIn("`#22` **User 22** — **78 pts** *(You)*", embed.description)


if __name__ == "__main__":
    unittest.main()
