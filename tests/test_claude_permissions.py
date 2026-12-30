"""Claude permission modes map to the intended CLI flags."""

from pathlib import Path
import unittest

from nexcli.providers import CliProvider


class ClaudePermissionTests(unittest.TestCase):
    def flags(self, **options):
        args, _ = CliProvider("claude", **options)._command("hi", None, None, None, (), Path("/tmp"))
        return args[args.index("--permission-mode") + 1], args[args.index("--tools") + 1]

    def test_default_and_unknown_modes_are_read_only(self):
        expected = ("plan", "Read,Glob,Grep")
        self.assertEqual(self.flags(), expected)
        self.assertEqual(self.flags(access_mode="workspace-write"), expected)
        self.assertEqual(self.flags(access_mode=None), expected)

    def test_edit_mode_has_no_shell(self):
        self.assertEqual(self.flags(access_mode="edit-files"), ("acceptEdits", "Read,Glob,Grep,Edit,Write"))

    def test_full_access(self):
        self.assertEqual(self.flags(access_mode="full-access"), ("bypassPermissions", "default"))


if __name__ == "__main__":
    unittest.main()
