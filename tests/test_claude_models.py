"""Claude choices come from the CLI's initialize response."""

import json
import unittest
from unittest.mock import patch

from nexcli.claude_models import list_models, parse_models, with_saved_model
from nexcli.providers import PROVIDERS, CliProvider

ROWS = [
    {"value": "default", "resolvedModel": "claude-new-9", "displayName": "Default", "supportedEffortLevels": ["low", "max"]},
    {"value": "opus", "resolvedModel": "claude-new-9", "displayName": "New 9", "supportedEffortLevels": ["low", "max"]},
    {"value": "claude-old-1", "resolvedModel": "claude-old-1", "displayName": "Old 1"},
    None, {"value": 3},
]


class ClaudeModelTests(unittest.TestCase):
    def test_reported_models_efforts_and_default(self):
        adapter = CliProvider("claude", config=parse_models(ROWS))
        self.assertEqual(adapter.models, [("claude-new-9", "New 9"), ("claude-old-1", "Old 1"),
                                          ("opus", "Opus (automatic version)")])
        self.assertEqual(adapter.default_model, "claude-new-9")
        for model in ("claude-new-9", "opus", None):
            self.assertEqual(adapter.efforts_for(model), ("low", "max"))
        self.assertEqual(adapter.efforts_for("claude-old-1"), ())

    def test_unusable_lists_are_rejected(self):
        for rows in (None, {}, [], [{"value": "default"}]):
            self.assertIsNone(parse_models(rows))

    def test_saved_choice_stays_selectable(self):
        config = parse_models(ROWS)
        self.assertIs(with_saved_model(config, "opus"), config)
        self.assertIn(("claude-gone-1", "claude-gone-1"), with_saved_model(config, "claude-gone-1")["models"])
        self.assertIs(with_saved_model(None, None), PROVIDERS["claude"])

    def test_cli_response_is_matched_and_no_prompt_is_sent(self):
        sent = []

        def read(args, cwd, stdin):
            sent.append(json.loads(stdin.read()))
            reply = {"type": "control_response", "response": {
                "subtype": "success", "request_id": "nexcli-models", "response": {"models": ROWS}}}
            return "noise\n" + json.dumps(reply)

        with patch("nexcli.claude_models.shutil.which", return_value="/fake/claude"), \
                patch("nexcli.claude_models.cli_read", side_effect=read):
            self.assertEqual(list_models(), parse_models(ROWS))
        self.assertEqual([entry["type"] for entry in sent], ["control_request"])
        with patch("nexcli.claude_models.shutil.which", return_value="/fake/claude"), \
                patch("nexcli.claude_models.cli_read", return_value="{}"), self.assertRaises(RuntimeError):
            list_models()


if __name__ == "__main__":
    unittest.main()
