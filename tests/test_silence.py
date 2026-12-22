from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cli import build_report, inspect_file, inspect_project
from cli.silence import matrix


class PackageCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'catalog.sqlite'
        self.source = self.root / 'main.py'
        self.source.write_text('from widget.api import run\n')
        with sqlite3.connect(self.db) as db:
            db.execute('''CREATE TABLE packages (
                name TEXT, version TEXT, upload_time TEXT,
                "scancode-license" TEXT, scan_status TEXT, license_expression TEXT
            )''')
            db.executemany('INSERT INTO packages VALUES (?, ?, ?, ?, ?, ?)', [
                ('widget', '2', '2023', 'GPL-3.0-only', 'detected', None),
                ('apachepkg', '1', '2023', None, 'missing', ' Apache-2.0 '),
                ('dual', '1', '2023', None, 'missing', 'MIT OR GPL-3.0-only'),
                ('unclear', '1', '2023', 'GPL-3.0-only', 'detected', 'MIT'),
                ('manual', '1', '2023', None, 'missing', None),
            ])

    def test_matrix_direction_and_all_compatible_values(self):
        self.assertEqual(len(matrix()), 63)
        self.source.write_text('import widget, apachepkg\n')
        for project, expected in [
            ('Apache-2.0', [('1,2', 'compatible'), ('0', 'conflict')]),
            ('gpl-3.0-only', [('1', 'compatible'), ('1,2', 'compatible')]),
            ('MIT', [('2', 'compatible'), ('0', 'conflict')]),
        ]:
            with self.subTest(project=project):
                scan = inspect_file(self.source, self.db, root=self.root, mapping={},
                                    project_license=project)
                checks = [item['compatibility'] for item in scan['imports']]
                self.assertEqual([(c['matrix_value'], c['status']) for c in checks], expected)
                report = build_report(scan)
                self.assertEqual(report['summary']['packages_checked'], 2)
                self.assertEqual(report['summary']['conflicts'],
                                 sum(status == 'conflict' for _, status in expected))
                self.assertEqual(report['problems'], [])

    def test_only_direct_imports_and_one_conflict_per_package(self):
        (self.root / 'extra.py').write_text('import foo\nimport widget as w\n')
        with patch('cli.project_evidence.scancode_expressions',
                   return_value=[{'status': 'identified', 'license': 'MIT'}]):
            (self.root / 'LICENSE').write_text('project license')
            scan = inspect_project(self.root, self.db, mapping={'foo': ['Widget']})
        report = build_report(scan)
        self.assertEqual(report['summary']['packages'], 2)
        self.assertEqual(report['summary']['conflicts'], 1)
        hit, = report['conflicts']
        self.assertEqual(hit['method'], 'silence')
        self.assertEqual(hit['downstream'], 'project')
        self.assertEqual(hit['upstream'].lower(), 'package:widget')
        self.assertNotIn('version', hit)
        self.assertEqual(hit['downstream_license'], 'MIT')
        self.assertEqual(hit['upstream_license'], 'GPL-3.0-only')
        self.assertEqual(hit['matrix_value'], '0')
        self.assertCountEqual(hit['locations'], [
            {'file': 'main.py', 'line': 1, 'import': 'widget.api'},
            {'file': 'extra.py', 'line': 1, 'import': 'foo'},
            {'file': 'extra.py', 'line': 2, 'import': 'widget'},
        ])
        self.assertEqual(report['relationships'], [])

    def test_conflicting_catalog_licenses_require_review_even_with_a_pin(self):
        (self.root / 'requirements.txt').write_text('widget==2\n')
        with sqlite3.connect(self.db) as db:
            db.execute('INSERT INTO packages VALUES (?, ?, ?, ?, ?, ?)',
                       ('widget', '1', '2022', 'MIT', 'detected', None))
        scan = inspect_file(self.source, self.db, root=self.root, mapping={}, project_license='MIT')
        report = build_report(scan)
        self.assertEqual(report['summary']['packages_checked'], 0)
        problem, = report['problems']
        self.assertEqual(problem['code'], 'unresolved_reference')
        self.assertCountEqual(problem['licenses'], ['MIT', 'GPL-3.0-only'])

    def test_unresolved_imports_and_licenses_stay_unchecked(self):
        self.source.write_text('import alias, dual, unclear\n')
        scan = inspect_project(self.root, self.db, project_license='MIT',
                               mapping={'alias': ['dual', 'apachepkg']})
        report = build_report(scan)
        self.assertEqual(report['conflicts'], [])
        self.assertEqual(report['summary']['packages_checked'], 0)
        self.assertEqual({(item['target'], item['code']) for item in report['problems']}, {
            ('package:alias', 'unresolved_reference'),
            ('package:dual', 'rule_missing'),
            ('package:unclear', 'unresolved_reference'),
        })

    def test_unsupported_or_missing_project_is_not_compatible(self):
        for license_id, code in [(None, 'license_missing'), ('LicenseRef-X', 'rule_missing')]:
            with self.subTest(license_id=license_id):
                scan = inspect_project(self.root, self.db, mapping={}, project_license=license_id)
                report = build_report(scan)
                self.assertEqual(report['summary']['packages_checked'], 0)
                self.assertEqual(report['conflicts'], [])
                problem, = report['problems']
                self.assertEqual((problem['target'], problem['code']), ('project', code))

    def test_only_a_supplied_license_identifier_can_resolve_missing_evidence(self):
        self.source.write_text('import manual\n')
        for answer, hits in [('GPL-3.0-only', 1), ('https://example.org/LICENSE', 0)]:
            with self.subTest(answer=answer):
                scan = inspect_project(self.root, self.db, mapping={}, project_license='MIT',
                                       license_fallback=lambda target: answer)
                report = build_report(scan)
                self.assertEqual(len(report['conflicts']), hits)
                self.assertEqual(report['summary']['packages_checked'], hits)
                self.assertEqual(len(report['problems']), 1 - hits)
