"""Registry and README checks using only synthetic compatibility metadata."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import compat


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.issue = compat.REPO + '/issues/42'
        self.device = {
            'model': 'Example', 'build': 'T-EXAMPLE-001', 'tizen': '9.0',
            'kernel': '5.4', 'arch': 'armv7l', 'date': '2024-02-29',
            'source': 'community', 'reporter': 'contributor', 'report': self.issue,
            'works': ['root'],
        }
        self.data = {'schema': 1, 'features': {'root': 'Example feature'}, 'devices': [self.device]}

    def test_schema_is_an_integer(self):
        for schema in (True, 1.0, '1'):
            with self.subTest(schema=schema), self.assertRaisesRegex(ValueError, 'schema'):
                compat.validate(dict(self.data, schema=schema))

    def test_duplicate_json_keys_are_not_silently_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'compatibility.json'
            path.write_text('{"devices": [{"works": [], "works": ["root"]}]}')
            with self.assertRaisesRegex(ValueError, 'duplicate.*works'):
                compat.load(path)

    def test_feature_definitions(self):
        for features in ({'root': False}, {'root': '   '}, {'root': 'OK', 'bad|key': 'extra'}):
            with self.subTest(features=features), self.assertRaisesRegex(ValueError, 'features'):
                compat.validate(dict(self.data, features=features))

    def test_bad_device_shapes_give_indexed_errors(self):
        for device in (None, [], dict(self.device, model=['TV']), dict(self.device, source={}),
                       dict(self.device, build=1), dict(self.device, tizen=9.0)):
            with self.subTest(device=device), self.assertRaisesRegex(ValueError, 'device 0'):
                compat.validate(dict(self.data, devices=[device]))

    def test_works_is_a_list_of_distinct_feature_names(self):
        for works in ('root', {'root': False}, [['root']], ['root', {}], ['root', 'root']):
            with self.subTest(works=works), self.assertRaisesRegex(ValueError, 'device 0.*works'):
                self.device['works'] = works
                compat.validate(self.data)

    def test_calendar_dates_are_canonical_for_sorting(self):
        for date in ('2026-02-29', '20240229', '2024-W09-4', '2024-2-9'):
            with self.subTest(date=date), self.assertRaisesRegex(ValueError, 'device 0.*date'):
                self.device['date'] = date
                compat.validate(self.data)

    def test_table_cells_cannot_break_rows_or_links(self):
        for field, value in (('model', 'A|B'), ('tizen', '9\n0'), ('build', 'T-EXAMPLE\n'),
                             ('reporter', '  '), ('reporter', 'name]'), ('reporter', 'name\\')):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, f'device 0.*{field}'):
                device = dict(self.device, **{field: value})
                compat.validate(dict(self.data, devices=[device]))

    def test_report_must_identify_an_issue_or_comment(self):
        for suffix in ('/', '/pull/1', '/issues/new', '/issues/0',
                       '/issues/1#issuecomment-', '/issues/1)'):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, 'device 0.*report'):
                self.device['report'] = compat.REPO + suffix
                compat.validate(self.data)

    def test_shared_build_preserves_both_report_links(self):
        comment = self.issue + '#issuecomment-123'
        self.data['devices'].append(dict(self.device, model='Other', reporter='other', report=comment))
        table = compat.render_table(compat.validate(self.data))
        self.assertIn(f'[contributor]({self.issue})', table)
        self.assertIn(f'[other]({comment})', table)

    def test_stale_table_check_and_repair(self):
        def run(flag):
            with patch.object(sys, 'argv', ['compat.py', flag]):
                return compat.main()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'README.md'
            stale = f'Intro\n{compat.START}\nold\n{compat.END}\nEnd\n'
            path.write_text(stale)
            with patch.object(compat, 'README', path), patch.object(compat, 'load', return_value=self.data):
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(run('--check'), 1)
                self.assertEqual(path.read_text(), stale)
                self.assertIn('python3 tools/tv_access/compat.py --write', error.getvalue())
                self.assertEqual(run('--write'), 0)
                self.assertEqual(path.read_text(), stale.replace('old', compat.render_table(self.data)))
                self.assertEqual(run('--check'), 0)
