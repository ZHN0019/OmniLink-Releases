"""Verify the separate public component boundary without GitHub writes."""
import io
import json
import os
import unittest
from unittest import mock
import zipfile
import public_engine_build_exchange as exchange


class PublicBuildTests(unittest.TestCase):
    def test_only_exact_public_repository_and_full_commit_are_accepted(self):
        with mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': exchange.REPOSITORY}), mock.patch.object(exchange, 'gh', return_value=json.dumps({'private': False})):
            self.assertEqual(exchange.identity('a' * 40), 'engine-build-' + 'a' * 40)
            with self.assertRaises(ValueError):
                exchange.identity('main')
        with mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'ZHN0019/OmniLink'}):
            with self.assertRaises(ValueError):
                exchange.identity('a' * 40)
        with mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': exchange.REPOSITORY}), mock.patch.object(exchange, 'gh', return_value=json.dumps({'private': True})):
            with self.assertRaises(ValueError):
                exchange.identity('a' * 40)

    def test_existing_published_or_different_build_is_never_reused(self):
        for draft, commit in [(False, 'a' * 40), (True, 'b' * 40)]:
            with mock.patch.object(exchange, 'gh', return_value=json.dumps([dict(tag_name='fixture', draft=draft, target_commitish=commit)])):
                with self.assertRaises(ValueError):
                    exchange.release('fixture', 'a' * 40)

    def test_bridge_extraction_rejects_paths_and_nonbridge_payloads(self):
        for name, valid in [('bridge_generated.rs', True), ('bridge_generated.io.rs', True), ('../bridge_generated.rs', False), ('application-secret.json', False)]:
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as archive:
                archive.writestr(name, b'fixture')
            data.seek(0)
            with zipfile.ZipFile(data) as archive:
                if valid:
                    self.assertEqual(len(exchange.bridge_members(archive)), 1)
                else:
                    with self.assertRaises(ValueError):
                        exchange.bridge_members(archive)


if __name__ == '__main__':
    unittest.main()
