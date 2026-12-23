from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from cli import inspect_file, inspect_project
from cli.package_names import build_package_names, has_package_names
from scan_bq import main as scan_bq


class LicenseInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'app.py'
        self.db = self.root / 'licenses.sqlite'
        with sqlite3.connect(self.db) as db:
            db.execute('''CREATE TABLE packages (
                name TEXT, version TEXT, upload_time TEXT,
                "scancode-license" TEXT, scan_status TEXT)''')
            db.executemany('INSERT INTO packages VALUES (?, ?, ?, ?, ?)', [
                ('Pillow', '1', '2020', 'MIT', 'detected'),
                ('Pillow', '2', '2021', 'MIT', 'detected'),
                ('Pillow', '3', '2022', 'HPND', 'detected'),
                ('python-dateutil', '1', '2020', 'Apache-2.0', 'detected'),
                ('my--package', '1', '2020', None, 'missing'),
                ('actual-dist', '1', '2020', 'BSD-3-Clause', 'detected'),
            ])

    def test_import_filtering_and_distinct_licenses(self):
        (self.root / 'helper.py').write_text('')
        (self.root / 'src' / 'internal').mkdir(parents=True)
        self.source.write_text('''
import os, PIL.Image as image, helper
from . import sibling
from ..other import thing
from internal.submodule import value
from PIL import Image
if False:
    import not_installed.submodule
def run():
    from dateutil import parser
raise RuntimeError("must never execute")
''')
        result = inspect_file(self.source, self.db, root=self.root, mapping={})
        entries = {row['import']: row for row in result['imports']}
        self.assertEqual(set(entries), {'PIL', 'dateutil', 'not_installed'})
        self.assertEqual(len(entries['PIL']['occurrences']), 2)
        labels = [row['scancode-license'] for row in entries['PIL']['license_results']]
        self.assertCountEqual(labels, ['MIT', 'HPND'])
        self.assertEqual(entries['not_installed']['status'], 'not_found')
        reasons = [row['reason'] for row in result['excluded_imports']]
        self.assertEqual(reasons.count('relative'), 2)
        self.assertEqual(reasons.count('project'), 2)
        self.assertIn('stdlib', reasons)

    def test_metadata_mapping_override_and_normalization(self):
        self.source.write_text('import custom\nimport my_package\n')
        result = inspect_file(self.source, self.db, root=self.root,
                              mapping={'custom': ['actual-dist']})
        entries = {row['import']: row for row in result['imports']}
        self.assertEqual(entries['custom']['resolution'], 'installed_metadata')
        self.assertEqual(entries['my_package']['license_results'][0]['scan_status'], 'missing')
        overridden = inspect_file(self.source, self.db, root=self.root,
                                  overrides={'custom': 'Pillow'}, mapping={})
        self.assertEqual(overridden['imports'][0]['candidate_packages'], ['Pillow'])
        self.assertEqual(overridden['imports'][0]['resolution'], 'explicit_mapping')

    def test_function_result_and_missing_database(self):
        self.source.write_text('from PIL import Image\n')
        result = inspect_file(self.source, db_path=self.db, root=self.root,
                              overrides={'PIL': 'Pillow'}, mapping={})
        self.assertIsInstance(result, dict)
        self.assertEqual(result['imports'][0]['status'], 'found')
        missing = self.root / 'does-not-exist.sqlite'
        with self.assertRaises(FileNotFoundError):
            inspect_file(self.source, db_path=missing, root=self.root, mapping={})
        self.assertFalse(missing.exists())

    def test_indexed_lookup_preserves_normalized_package_matches(self):
        self.source.write_text('import my_package\nimport kelvin\nimport absent_package\n')
        with sqlite3.connect(self.db) as db:
            db.executemany('INSERT INTO packages VALUES (?, ?, ?, ?, ?)', [
                ('My.Package', '2', '2021', 'MIT', 'detected'),
                ('MY__PACKAGE', '3', '2022', 'Apache-2.0', 'detected'),
                ('my_package_extra', '1', '2020', 'BSD-3-Clause', 'detected'),
                ('Kelvin', '1', '2020', 'MIT', 'detected'),
                ('Kelvin', '2', '2021', 'ISC', 'detected'),
                ('kelvin', '3', '2022', 'MIT', 'detected'),
            ])
        original = inspect_file(self.source, self.db, root=self.root, mapping={})
        with sqlite3.connect(self.db) as db:
            self.assertFalse(has_package_names(db))
            db.execute('CREATE INDEX packages_name ON packages(name COLLATE NOCASE)')
            build_package_names(db)
        with patch('cli.licenses.build_package_names', side_effect=AssertionError):
            indexed = inspect_file(self.source, self.db, root=self.root, mapping={})
        self.assertEqual(indexed, original)
        entries = {row['import']: row for row in indexed['imports']}
        self.assertEqual({row['name'] for row in entries['my_package']['license_results']},
                         {'My.Package', 'MY__PACKAGE', 'my--package'})
        self.assertCountEqual([row['name'] for row in entries['kelvin']['license_results']],
                              ['Kelvin', 'Kelvin', 'kelvin'])
        self.assertEqual(entries['absent_package']['status'], 'not_found')

    def test_import_and_rebuild_package_names(self):
        source = self.root / 'packages.jsonl'
        source.write_text(
            '{"name":"My.Package","version":"1"}\n'
            '{"name":"My.Package","version":"2"}\n'
            '{"name":"my__package"}\n{"name":""}\n{"name":null}\n',
            encoding='utf-8',
        )
        catalog = self.root / 'imported.sqlite'
        command = ['scan_bq.py', '--db', str(catalog)]
        load = [*command, '--input', str(source), '--import-only']
        expected = [('my-package', 'My.Package'), ('my-package', 'my__package')]
        query = 'SELECT normalized_name, original_name FROM package_names ORDER BY original_name'
        with patch('sys.argv', load):
            scan_bq()
            with sqlite3.connect(catalog) as db:
                self.assertEqual(db.execute(query).fetchall(), expected)
                db.execute('DROP TABLE package_names')
            # A completed import from an older version needs only the missing table.
            scan_bq()
        with sqlite3.connect(catalog) as db:
            self.assertEqual(db.execute(query).fetchall(), expected)
            db.execute("UPDATE packages SET name = 'new_name' WHERE name = 'my__package'")
        source.unlink()
        with patch('sys.argv', [*command, '--rebuild-package-names']):
            scan_bq()
        with sqlite3.connect(catalog) as db:
            self.assertEqual(db.execute(query).fetchall(), [expected[0], ('new-name', 'new_name')])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM packages').fetchone()[0], 5)

    def test_project_license_and_package_lookup_ignore_pins(self):
        self.source.write_text('import PIL\nimport dateutil\n', encoding='utf-8')
        license_file = self.root / 'LICENSE.md'
        license_file.write_text('SPDX-License-Identifier: Apache-2.0\n', encoding='utf-8')
        (self.root / 'requirements.txt').write_text(
            'pillow==3\npython_dateutil==2\npython-dateutil==3\n', encoding='utf-8'
        )
        with patch('cli.project_evidence.scancode_expressions',
                   return_value=[{'status': 'identified', 'license': 'Apache-2.0'}]):
            report = inspect_project(self.root, self.db, mapping={}, license_fallback=self.fail)
        self.assertEqual(report['project_license']['license'], 'Apache-2.0')
        self.assertEqual(report['project_license']['files'][0]['file'], str(license_file))
        dependencies = {row['import']: row for row in report['imports']}
        self.assertCountEqual(dependencies['PIL']['compatibility']['license_candidates'],
                              ['HPND', 'MIT'])
        dateutil = dependencies['dateutil']
        self.assertNotIn('version_evidence', dateutil)
        self.assertEqual(dateutil['compatibility']['upstream_license'], 'Apache-2.0')
        self.assertEqual(dateutil['compatibility']['status'], 'compatible')

    def test_separate_root_declarations(self):
        self.source.write_text('import PIL\n', encoding='utf-8')
        (self.root / 'LICENSE').write_text('SPDX-License-Identifier: MIT\n', encoding='utf-8')
        (self.root / 'COPYING').write_text('SPDX-License-Identifier: ISC\n', encoding='utf-8')
        with patch('cli.project_evidence.scancode_expressions', return_value=[
            {'status': 'identified', 'license': 'ISC'},
            {'status': 'identified', 'license': 'MIT'},
        ]):
            result = inspect_project(self.root, self.db, mapping={})
        self.assertEqual(result['project_license']['status'], 'ambiguous')
        self.assertEqual(len(result['project_license']['files']), 2)

    def test_project_license_text_and_name_lookup_without_installed_version(self):
        self.source.write_text('import dateutil\n', encoding='utf-8')
        (self.root / 'LICENSE').write_text('A full license without an SPDX header.\n', encoding='utf-8')
        with patch('cli.project_evidence.scancode_expressions',
                   return_value=[{'status': 'identified', 'license': 'MIT'}]) as scan:
            with patch('importlib.metadata.version', side_effect=AssertionError):
                result = inspect_project(self.root, self.db, mapping={})
        scan.assert_called_once_with(['A full license without an SPDX header.\n'])
        self.assertEqual(result['project_license']['files'][0]['source'], 'scancode')
        self.assertEqual(result['imports'][0]['compatibility']['upstream_license'], 'Apache-2.0')

    def test_root_detection_and_absolute_project_import(self):
        (self.root / 'pyproject.toml').write_text('')
        package = self.root / 'my_app'
        package.mkdir()
        (package / '__init__.py').write_text('')
        source = package / 'main.py'
        source.write_text('import my_app.tools\nfrom .tools import helper\nimport PIL\n')
        result = inspect_file(source, self.db, mapping={})
        self.assertEqual(result['project_root'], str(self.root))
        self.assertEqual([row['import'] for row in result['imports']], ['PIL'])
        self.assertEqual({row['reason'] for row in result['excluded_imports']},
                         {'project', 'relative'})


if __name__ == '__main__':
    unittest.main()
