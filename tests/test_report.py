from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from cli import build_report, inspect_file, inspect_project
from cli.__main__ import main


class CompactReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = self.root / 'catalog.sqlite'
        with sqlite3.connect(self.db) as db:
            db.execute('''CREATE TABLE packages (
                name TEXT, version TEXT, upload_time TEXT,
                "scancode-license" TEXT, scan_status TEXT
            )''')
            db.executemany('INSERT INTO packages VALUES (?, ?, ?, ?, ?)', [
                ('transformers', '1', '2020', 'Apache-2.0', 'detected'),
                ('missing_license', '1', '2020', None, 'missing'),
                ('old_package', '1', '2020', 'MIT', 'detected'),
            ])
        (self.root / 'LICENSE').write_text('license text', encoding='utf-8')
        (self.root / 'requirements.txt').write_text(
            'transformers==1\nmissing_license==1\nold_package==2\n', encoding='utf-8',
        )
        (self.root / 'main.py').write_text(
            'import absent_package\nimport missing_license\nimport old_package\n'
            'from transformers import AutoModel\n'
            'AutoModel.from_pretrained("org/model")\n'
            'AutoModel.from_pretrained(model_name)\n', encoding='utf-8',
        )
        (self.root / 'second.py').write_text(
            'from transformers import AutoModel\nAutoModel.from_pretrained("org/model")\n',
            encoding='utf-8',
        )
        self.cards = {
            'org/model': {'license': 'apache-2.0', 'base_model': 'org/base',
                          'datasets': ['org/corpus', 'org/unavailable']},
            'org/base': {'license': 'custom-license'},
            'org/corpus': {'license': 'apache-2.0'},
        }
        self.scan_patch = patch('cli.project_evidence.scancode_expressions',
                                return_value=[{'status': 'identified', 'license': 'MIT'}])
        self.scan_patch.start()
        self.addCleanup(self.scan_patch.stop)

    def fetch(self, kind, identifier, revision):
        if identifier == 'org/unavailable':
            raise OSError('network unavailable')
        return {'cardData': self.cards[identifier], 'sha': 'example-commit'}

    def test_compact_report_keeps_lineage_conflicts_and_gaps(self):
        (self.root / 'broken.py').write_text('def invalid(:', encoding='utf-8')
        scan = inspect_project(self.root, self.db, mapping={}, check_models=True,
                               fetch_metadata=self.fetch)
        report = build_report(scan)
        self.assertEqual(set(report), {'project', 'summary', 'licenses', 'relationships',
                                       'conflicts', 'problems'})
        self.assertEqual(report['summary']['python_files'], 2)
        self.assertEqual(report['summary']['packages'], 4)
        self.assertEqual(report['summary']['models'], 2)
        self.assertEqual(report['summary']['datasets'], 2)
        self.assertEqual(len(report['licenses']), 5)
        self.assertFalse(any(item['type'] == 'package' for item in report['licenses']))
        project = report['licenses'][0]
        self.assertEqual(project['license'], 'MIT')
        self.assertEqual(project['source'], ['LICENSE'])
        self.assertTrue(all(set(item) == {'id', 'type', 'name', 'license', 'source'}
                            for item in report['licenses']))
        calls = [item for item in report['relationships'] if item['type'] == 'loads_model']
        self.assertEqual([(item['file'], item['line']) for item in calls],
                         [('main.py', 5), ('second.py', 2)])
        self.assertEqual(report['summary']['conflicts'], 1)
        conflict, = report['conflicts']
        self.assertEqual((conflict['downstream'], conflict['upstream']),
                         ('project', 'model:org/model@'))
        self.assertEqual(conflict['locations'], [
            {'file': filename, 'line': line, 'column': 1,
             'loader': 'transformers.AutoModel.from_pretrained',
             'path': ['project', 'model:org/model@']}
            for filename, line in [('main.py', 5), ('second.py', 2)]
        ])
        self.assertIn({'name': 'State Changes', 'downstream': 'can', 'upstream': 'must'},
                      conflict['terms'])
        codes = {(item['target'], item['code']) for item in report['problems']}
        self.assertTrue({
            ('package:absent_package', 'package_not_found'),
            ('package:missing_license', 'license_missing'),
            ('model:org/base@', 'rule_missing'),
            ('model:org/base@', 'datasets_not_disclosed'),
            ('dataset:org/unavailable@', 'scan_error'),
            ('dataset:org/unavailable@', 'license_missing'),
            ('project', 'scan_error'),
            ('project', 'unresolved_reference'),
        }.issubset(codes))
        self.assertFalse(any(target == 'package:old_package' for target, code in codes))
        self.assertEqual(report['summary']['packages_checked'], 2)
        self.assertEqual(report['summary']['problems'], len(report['problems']))
        self.assertEqual(sum(item['code'] == 'rule_missing' for item in report['problems']), 1)
        self.assertNotIn('requested_revision', json.dumps(report))

    def test_locations_follow_each_entry_point_to_shared_upstream_conflict(self):
        # Two different loads pass through the same base. A third reaches the
        # same dataset via another edge and must stay out of the first group.
        self.cards = {
            'org/model': {'license': 'mit', 'base_model': 'org/base', 'datasets': []},
            'org/other': {'license': 'mit', 'base_model': 'org/base', 'datasets': []},
            'org/base': {'license': 'mit', 'base_model': [], 'datasets': ['org/corpus']},
            'org/third': {'license': 'mit', 'base_model': [], 'datasets': ['org/corpus']},
            'org/corpus': {'license': 'cc-by-nc-4.0'},
        }
        (self.root / 'second.py').write_text(
            'from transformers import AutoModel as M\n'
            'M.from_pretrained("org/other", revision="v2")\n', encoding='utf-8')
        nested = self.root / 'src'
        nested.mkdir()
        (nested / 'third.py').write_text(
            'import transformers as t\nx = t.AutoModel.from_pretrained("org/third")\n',
            encoding='utf-8')
        scan = inspect_project(self.root, self.db, mapping={}, check_models=True,
                               fetch_metadata=self.fetch)
        report = build_report(scan)
        self.assertEqual(report['summary']['conflicts'], 2)
        groups = {(c['downstream'], c['upstream']): c['locations']
                  for c in report['conflicts']}
        corpus = 'dataset:org/corpus@'
        base = 'model:org/base@'
        self.assertEqual([(loc['file'], loc['line'], loc['path'])
                          for loc in groups[base, corpus]], [
            ('main.py', 5, ['project', 'model:org/model@', base, corpus]),
            ('second.py', 2, ['project', 'model:org/other@v2', base, corpus]),
        ])
        third, = groups['model:org/third@', corpus]
        self.assertEqual(third['file'], 'src/third.py')
        self.assertEqual(third['path'], ['project', 'model:org/third@', corpus])

    def test_same_line_loads_keep_distinct_columns_and_skip_dynamic_ids(self):
        first = 'M.from_pretrained("org/model")'
        source = self.root / 'main.py'
        source.write_text(
            'from transformers import AutoModel as M\n'
            f'{first}, {first}, M.from_pretrained(variable)\n', encoding='utf-8')
        scan = inspect_file(source, self.db, root=self.root, mapping={}, check_models=True,
                            fetch_metadata=self.fetch)
        conflict, = build_report(scan)['conflicts']
        self.assertEqual([(loc['file'], loc['line'], loc['column'])
                          for loc in conflict['locations']],
                         [('main.py', 2, 1), ('main.py', 2, len(first) + 3)])

    def test_cycle_and_limit_keep_only_reached_conflict_locations(self):
        self.cards = {
            'org/model': {'license': 'mit', 'base_model': 'org/base', 'datasets': []},
            'org/base': {'license': 'apache-2.0', 'base_model': 'org/model',
                         'datasets': ['org/corpus']},
            'org/corpus': {'license': 'cc-by-nc-4.0'},
        }
        with patch('cli.models.MAX_DEPTH', 1):
            scan = inspect_project(self.root, self.db, mapping={}, check_models=True,
                                   fetch_metadata=self.fetch)
        report = build_report(scan)
        self.assertTrue(any(p['code'] == 'traversal_limit' for p in report['problems']))
        model, base = 'model:org/model@', 'model:org/base@'
        self.assertEqual(report['summary']['conflicts'], 2)
        paths = {(c['downstream'], c['upstream']): [loc['path'] for loc in c['locations']]
                 for c in report['conflicts']}
        self.assertEqual(paths, {
            (model, base): [['project', model, base]] * 2,
            (base, model): [['project', model, base, model]] * 2,
        })

    def test_cli_outputs_same_compact_report_to_file_and_stdout(self):
        output = self.root / 'report.json'
        command = ['hilarscan', str(self.root), '--db', str(self.db), '--models']
        with patch('cli.licenses.hub_metadata', side_effect=self.fetch):
            with patch.object(sys, 'argv', command), redirect_stdout(io.StringIO()) as stream:
                main()
            expected = json.loads(stream.getvalue())
            with patch.object(sys, 'argv', command + ['-o', str(output)]):
                with redirect_stdout(io.StringIO()) as stream:
                    main()
            self.assertEqual(stream.getvalue(), '')
        self.assertEqual(json.loads(output.read_text(encoding='utf-8')), expected)
        self.assertEqual(expected['conflicts'][0]['locations'][0]['file'], 'main.py')

    def test_cli_checks_imports_by_default_and_preserves_model_conflicts(self):
        with sqlite3.connect(self.db) as db:
            db.execute('UPDATE packages SET "scancode-license" = ? WHERE name = ?',
                       ('GPL-3.0-only', 'transformers'))
        command = ['hilarscan', str(self.root), '--db', str(self.db), '--project-license', 'MIT']
        for args, count in [([], 1), (['--models'], 2)]:
            with self.subTest(args=args), patch('cli.licenses.hub_metadata', side_effect=self.fetch):
                with patch.object(sys, 'argv', command + args), redirect_stdout(io.StringIO()) as out:
                    main()
                report = json.loads(out.getvalue())
                self.assertEqual(report['summary']['conflicts'], count)
                self.assertEqual(report['summary']['packages_checked'], 2)
                package, = [c for c in report['conflicts'] if c.get('method') == 'silence']
                self.assertEqual(package['upstream'], 'package:transformers')
                self.assertEqual([(loc['file'], loc['line']) for loc in package['locations']],
                                 [('main.py', 4), ('second.py', 1)])


if __name__ == '__main__':
    unittest.main()
