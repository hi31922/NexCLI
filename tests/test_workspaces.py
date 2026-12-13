"""Workspace resolution and migration use temporary user directories."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nexcli.local_state import LocalState


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        home = patch.object(Path, 'home', return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        environment = patch.dict(os.environ, {
            'XDG_CONFIG_HOME': str(self.home / 'config'),
            'XDG_DATA_HOME': str(self.home / 'data'),
        })
        environment.start()
        self.addCleanup(environment.stop)

    def test_all_providers_use_current_home_even_if_old_workspaces_exist(self):
        state = LocalState()
        (state.data_dir / 'workspace').mkdir(parents=True)
        other_home = self.home / 'Other User'
        other_home.mkdir()
        for home in (self.home, other_home):
            with self.subTest(home=home), patch.object(Path, 'home', return_value=home):
                for provider in ('codex', 'claude', 'gemini-api', 'grok', 'antigravity'):
                    self.assertEqual(state.workspace_path(provider), home)
                    self.assertEqual(state.workspace(provider), str(home))
                self.assertFalse((home / 'Projects').exists())

    def test_legacy_setting_and_new_provider_choices_survive_reopening(self):
        state = LocalState()
        legacy = self.home / 'old-project'
        legacy.mkdir()
        state.write(state.config_file, {'project': str(legacy), 'language': 'tr'})
        state.write(state.history_file, {'saved': {'provider': 'grok', 'cwd': str(legacy)}})
        state = LocalState()
        self.assertEqual(state.workspace('codex'), str(legacy))
        self.assertEqual(state.workspace_path('grok'), self.home)
        grok = self.home / 'grok-project'
        grok.mkdir()
        state.set_project('grok', str(grok))
        state.save_settings()
        state = LocalState()
        self.assertEqual(state.workspace('grok'), str(grok))
        self.assertEqual(state.workspace('codex'), str(legacy))
        self.assertEqual(state.settings['language'], 'tr')
        self.assertEqual(state.history['saved']['cwd'], str(legacy))
        state.set_project('codex', None)
        state.save_settings()
        self.assertEqual(LocalState().workspace_path('codex'), self.home)
        self.assertEqual(LocalState().workspace_path('grok'), grok)

    def test_missing_explicit_folder_is_reported(self):
        state = LocalState()
        state.set_project('grok', str(self.home / 'missing'))
        with self.assertRaises(ValueError):
            state.workspace('grok')
        self.assertFalse((self.home / 'Projects').exists())
