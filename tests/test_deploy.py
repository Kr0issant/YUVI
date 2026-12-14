import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.deploy import DeployCog, validate_branch_name


class ValidateBranchNameTests(unittest.TestCase):
    def test_accepts_valid_branches(self):
        for name in ("main", "staging", "hotfix-auth", "feat/bulk-merit", "release_v1.2"):
            with self.subTest(name=name):
                self.assertEqual(validate_branch_name(f"  {name} "), name)

    def test_rejects_injection_and_malformed_branches(self):
        bad_names = [
            "",
            "   ",
            "-flag",
            "--upload-pack=evil",
            "main; rm -rf /",
            "main && id",
            "main | cat /etc/passwd",
            "$(whoami)",
            "`id`",
            "feat/../secret",
            "feat//double",
            "feat/@{0}",
            "feat.lock",
            "feat/",
            "feat.",
            "a" * 101,
        ]
        for bad in bad_names:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_branch_name(bad)


class DeployCogTests(unittest.IsolatedAsyncioTestCase):
    def _make_interaction(self, user_id: int = 12345):
        interaction = MagicMock()
        interaction.user = SimpleNamespace(id=user_id)
        interaction.response = MagicMock()
        interaction.response.send_message = AsyncMock()
        interaction.response.defer = AsyncMock()
        interaction.followup = MagicMock()
        interaction.followup.send = AsyncMock()
        return interaction

    async def test_deploy_api_executes_without_shell_and_reports_success(self):
        cog = DeployCog(MagicMock())
        interaction = self._make_interaction()

        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate = AsyncMock(return_value=(b"==> Reinforce API restarted.\n", None))

        with (
            patch("cogs.deploy.shutil.which", return_value="/usr/local/bin/deploy"),
            patch("cogs.deploy.asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as exec_mock,
        ):
            await cog.deploy.callback(cog, interaction, service="api", branch="staging")

        exec_mock.assert_awaited_once_with(
            "/usr/local/bin/deploy",
            "--api",
            "--branch",
            "staging",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        interaction.followup.send.assert_awaited_once()
        sent_msg = interaction.followup.send.call_args.args[0]
        self.assertIn("Deployed **api** from `staging`", sent_msg)

    async def test_deploy_rejects_malicious_branch_before_spawning(self):
        cog = DeployCog(MagicMock())
        interaction = self._make_interaction()

        with patch("cogs.deploy.asyncio.create_subprocess_exec", new=AsyncMock()) as exec_mock:
            await cog.deploy.callback(cog, interaction, service="api", branch="main; whoami")

        exec_mock.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        self.assertIn("Invalid branch name", interaction.response.send_message.call_args.args[0])

    async def test_deploy_both_responds_before_detached_spawn(self):
        cog = DeployCog(MagicMock())
        interaction = self._make_interaction()

        fake_proc = MagicMock()
        fake_proc.wait = AsyncMock(return_value=0)

        with (
            patch(
                "cogs.deploy.shutil.which",
                side_effect=lambda cmd: "/usr/bin/systemd-run" if cmd == "systemd-run" else "/usr/local/bin/deploy",
            ),
            patch("cogs.deploy.asyncio.create_subprocess_exec", new=AsyncMock(return_value=fake_proc)) as exec_mock,
        ):
            await cog.deploy.callback(cog, interaction, service="both", branch="main")

        interaction.response.send_message.assert_awaited_once()
        exec_mock.assert_awaited_once()
        args = exec_mock.call_args.args
        self.assertEqual(args[0], "/usr/bin/systemd-run")
        self.assertEqual(args[1], "--no-block")
        self.assertTrue(args[2].startswith("--unit=yuvi-deploy-"))
        self.assertEqual(args[3:], ("/usr/local/bin/deploy", "--all", "--branch", "main"))


if __name__ == "__main__":
    unittest.main()

