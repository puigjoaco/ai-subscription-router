"""Publish decision for the hourly public copy timer."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('publish_public_copy', ROOT / 'scripts/publish-public-copy.py')
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)

HEAD = '2c8881a0d1b2c3d4e5f60718293a4b5c6d7e8f90'


class PublishDecisionTests(unittest.TestCase):
    def test_source_and_decision(self):
        cases = (
            ('current short sha', 'Sync with the private repo (2026-12-11)\n\nSource commit: 2c8881a\n', '2c8881a', False),
            ('current full sha', f'Sync\n\nSource commit: {HEAD}\n', HEAD, False),
            ('with trailers', 'Sync\n\nSource commit: 2c8881a\n\nCo-authored-by: A <a@example.com>\n', '2c8881a', False),
            ('older source', 'Sync\n\nSource commit: 731155f\n', '731155f', True),
            ('no trailer', 'Manual edit on the public copy\n', None, True),
            ('too short', 'Sync\n\nSource commit: 2c88\n', None, True),
            ('not at line start', 'Sync\n\nSee Source commit: 2c8881a\n', None, True),
        )
        for name, message, source, publish in cases:
            with self.subTest(name):
                self.assertEqual(publisher.published_source(message), source)
                self.assertEqual(publisher.needs_publish(HEAD, message), publish)


    def test_failed_export_check_never_publishes(self):
        calls = []

        def git(repo, *args, **kwargs):
            calls.append(args[0])
            return {'rev-parse': HEAD, 'log': 'Sync\n\nSource commit: 731155f\n'}.get(args[0], '')

        def run(args, label, **kwargs):
            calls.append(label)
            if '--check' in map(str, args):
                raise publisher.Failure('export-public.py --check failed (exit 1)')

        with tempfile.TemporaryDirectory() as clone:
            (Path(clone) / '.git').mkdir()
            with patch.object(publisher, 'CLONE', Path(clone)), \
                    patch.object(publisher.site_config, 'load', return_value={'source_checkout': clone}), \
                    patch.object(publisher, 'git', side_effect=git), \
                    patch.object(publisher, 'network', side_effect=git), \
                    patch.object(publisher, 'run', side_effect=run):
                with self.assertRaises(publisher.Failure):
                    publisher.publish()
        self.assertFalse({'rsync', 'commit', 'push'} & set(calls), calls)


if __name__ == '__main__':
    unittest.main()
