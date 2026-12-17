from collections import Counter
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from cli import inspect_file, inspect_project


class ModelInspectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'example.py'
        # Use the fixture releases even on hosts with other versions installed.
        (self.root / 'requirements.txt').write_text('Pillow==1\ntransformers==1\npeft==1\n')
        self.db = self.root / 'licenses.sqlite'
        with sqlite3.connect(self.db) as db:
            db.execute('''CREATE TABLE packages (
                name TEXT, version TEXT, upload_time TEXT, "scancode-license" TEXT,
                scan_status TEXT, license_expression TEXT
            )''')
            db.executemany('INSERT INTO packages VALUES (?, ?, ?, ?, ?, ?)', [
                ('Pillow', '1', '2020', 'MIT', 'detected', None),
                ('transformers', '1', '2020', None, 'missing', 'Apache-2.0'),
                ('peft', '1', '2020', 'Apache-2.0', 'detected', None),
            ])

    def inspect(self, source, fetch, **kwargs):
        self.source.write_text(source, encoding='utf-8')
        return inspect_file(self.source, self.db, root=self.root, mapping={},
                            check_models=True, fetch_metadata=fetch, **kwargs)

    def test_source_to_transitive_licenses_and_manual_source(self):
        responses = {
            ('model', 'org/merge', 'release/v1'): {
                'sha': 'merge-sha',
                'cardData': {'license': 'mit', 'base_model': ['org/one', 'org/two'],
                             'base_model_relation': 'merge', 'datasets': []},
            },
            ('model', 'org/one', None): {
                'cardData': {'license': 'apache-2.0', 'base_model': [],
                             'datasets': ['org/corpus', 'org/manual']},
            },
            ('model', 'org/two', None): {
                'cardData': {'license': 'mit', 'base_model': ['org/one'],
                             'datasets': ['org/corpus', 'org/manual']},
            },
            ('dataset', 'org/corpus', None): {
                'cardData': {'license': 'cc-by-nc-4.0'}, 'tags': ['license:cc-by-4.0'],
            },
        }
        fetched = Counter()
        asked = []

        def fetch(kind, identifier, revision):
            key = (kind, identifier, revision)
            fetched[key] += 1
            if identifier == 'org/manual':
                raise HTTPError('', 404, 'Not Found', {}, None)
            return responses[key]

        def ask(target):
            asked.append(target)
            return 'https://example.org/data/LICENSE'

        report = self.inspect(
            'import PIL\nfrom transformers import AutoModel as M\n'
            'M.from_pretrained("org/merge", revision="release/v1")\n'
            'M.from_pretrained("org/merge", revision="release/v1")\n',
            fetch, flag_model_licenses=['CC-BY-NC-4.0'], license_fallback=ask,
        )
        packages = {entry['import']: entry for entry in report['imports']}
        self.assertEqual(packages['PIL']['license_results'][0]['scancode-license'], 'MIT')
        self.assertEqual(packages['transformers']['license_evidence'][0]['license'], 'Apache-2.0')
        models = report['models']
        self.assertEqual([load['line'] for load in models['loads']], [3, 4])
        self.assertEqual(models['assets'][0]['commit'], 'merge-sha')
        self.assertEqual(models['assets'][0]['requested_revision'], 'release/v1')
        self.assertEqual(list(fetched.values()), [1] * 5)
        self.assertEqual([target['id'] for target in asked], [str(self.root), 'org/manual'])
        assets = {item['repo_id']: item for item in models['assets']}
        self.assertEqual(assets['org/manual']['http_status'], 404)
        self.assertEqual(assets['org/manual']['licenses'],
                         [{'source': 'user', 'url': 'https://example.org/data/LICENSE'}])
        self.assertIn('license_missing', assets['org/manual']['issues'])
        self.assertIn('license_metadata_disagrees', assets['org/corpus']['issues'])
        hits = [item for item in models['findings'] if item['issue'] == 'license_flagged']
        self.assertEqual([hit['load_index'] for hit in hits], [0, 1])
        self.assertEqual([edge['relation'] for edge in hits[0]['path']], ['merge', 'trained_on'])
        self.assertEqual(hits[0]['asset_id'], assets['org/corpus']['id'])
        self.assertFalse(models['truncated'])

    def test_static_call_resolution(self):
        (self.root / 'local_model').mkdir()
        fetched = []

        def fetch(kind, identifier, revision):
            fetched.append((kind, identifier, revision))
            return {'cardData': {'license': 'mit'}}

        result = self.inspect(
            'import transformers as t\nfrom peft import PeftModel as Adapter\n'
            't.AutoTokenizer.from_pretrained("org/tokenizer")\n'
            'other.from_pretrained("org/unrelated")\n'
            't.AutoModel.from_pretrained(identifier)\n'
            't.AutoModel.from_pretrained("org/model", revision=branch)\n'
            't.AutoModel.from_pretrained("local_model")\n'
            'Adapter.from_pretrained(base, model_id="org/adapter", revision="42")\n',
            fetch,
        )['models']
        self.assertEqual(fetched, [('model', 'org/adapter', '42')])
        self.assertEqual([load.get('reason') for load in result['loads']], [
            'dynamic_model_id', 'unresolved_revision', 'local_path_or_invalid_model_id', None,
        ])

    def test_propagated_model_and_revision_reach_hub_before_reassignment(self):
        fetched = []

        def fetch(kind, identifier, revision):
            fetched.append((kind, identifier, revision))
            return {'cardData': {'license': 'apache-2.0'}}

        models = self.inspect(
            'from transformers import AutoModel as M, pipeline\n'
            'owner, name = "org", "demo"\n'
            'model = f"{owner}/{name}"\n'
            'revision = "release/" + "v2"\n'
            'model = M.from_pretrained(model, revision=revision)\n'
            'pipeline("translation", model=model)\n',
            fetch, project_license='MIT',
        )['models']
        self.assertEqual(fetched, [('model', 'org/demo', 'release/v2')])
        self.assertEqual(models['loads'][0]['asset_id'], 'model:org/demo@release/v2')
        self.assertEqual(models['loads'][1]['reason'], 'dynamic_model_id')
        self.assertEqual(models['compatibility']['comparisons'][0]['status'], 'conflict')

    def test_liagent_checks_ai_edges_with_upstream_first_rules(self):
        cards = {
            'org/model': {'license': 'apache-2.0', 'base_model': 'org/base',
                          'datasets': ['org/research', 'org/unknown']},
            'org/base': {'license': 'apache-2.0', 'base_model': [], 'datasets': []},
            'org/research': {'license': 'cc-by-nc-4.0'},
            'org/unknown': {'license': 'cc-by-sa-3.0'},
        }

        def fetch(kind, identifier, revision):
            return {'cardData': cards[identifier]}

        report = self.inspect(
            'import PIL\nfrom transformers import AutoModel\n'
            'AutoModel.from_pretrained("org/model")\n',
            fetch, project_license='MIT',
        )
        models = report['models']
        comparisons = {item['upstream_asset_id']: item
                       for item in models['compatibility']['comparisons']}
        self.assertEqual(len(comparisons), 4)
        self.assertEqual(comparisons['model:org/model@']['relation'], 'loads_model')
        self.assertEqual(comparisons['model:org/base@']['status'], 'compatible')
        unsupported = comparisons['dataset:org/unknown@']
        self.assertEqual(unsupported['status'], 'not_evaluated')
        self.assertEqual(unsupported['upstream']['status'], 'unsupported')

        hit = next(item for item in models['findings']
                   if item['issue'] == 'liagent_conflict'
                   and item['asset_id'] == 'dataset:org/research@')
        self.assertEqual(models['loads'][hit['load_index']]['line'], 3)
        self.assertEqual(hit['path'][0]['relation'], 'trained_on')
        self.assertIn(
            {'term': 'Commercial Use', 'downstream': 'can', 'upstream': 'cannot',
             'downstream_is_default': False, 'upstream_is_default': False},
            hit['compatibility']['conflicts'],
        )
        self.assertEqual(report['imports'][0]['license_results'][0]['scancode-license'], 'MIT')

    def test_cycle_and_traversal_limit(self):
        links = {'org/a': ['org/a', 'org/b'], 'org/b': ['org/a', 'org/c']}

        def fetch(kind, identifier, revision):
            return {'cardData': {'license': 'mit', 'base_model': links[identifier]}}

        with patch('cli.models.MAX_DEPTH', 1):
            report = self.inspect(
                'from transformers import AutoModel\nAutoModel.from_pretrained("org/a")\n',
                fetch,
            )['models']
        self.assertEqual([item['repo_id'] for item in report['assets']], ['org/a', 'org/b'])
        self.assertTrue(report['truncated'])
        limit = [item for item in report['findings'] if item['issue'] == 'traversal_limit']
        self.assertEqual(len(limit), 1)
        self.assertEqual(len(limit[0]['path']), 2)

    def test_directory_shares_model_and_package_evidence_across_source_files(self):
        nested = self.root / 'feature'
        nested.mkdir()
        child = nested / 'model.py'
        source = (
            'import PIL\nimport absent_dependency\n'
            'from transformers import AutoModel\nAutoModel.from_pretrained("org/model")\n'
        )
        self.source.write_text(source, encoding='utf-8')
        child.write_text(source, encoding='utf-8')
        (self.root / 'LICENSE').write_text('SPDX-License-Identifier: MIT\n', encoding='utf-8')
        broken = nested / 'broken.py'
        broken.write_text('def fail(:\n', encoding='utf-8')
        env = self.root / 'custom-env'
        env.mkdir()
        (env / 'pyvenv.cfg').touch()
        (env / 'ignored.py').write_text('import ignored_venv\n', encoding='utf-8')
        (self.root / 'another.py').symlink_to(child)
        fetched, asked = Counter(), []

        def fetch(kind, identifier, revision):
            fetched[identifier] += 1
            card = ({'license': 'apache-2.0', 'datasets': ['org/corpus']}
                    if kind == 'model' else {'license': 'cc-by-nc-4.0'})
            return {'cardData': card}

        def ask(target):
            asked.append(target)
            return 'MIT'

        with patch('cli.project_evidence.scancode_expressions',
                   return_value=[{'status': 'identified', 'license': 'MIT'}]):
            report = inspect_project(self.root, self.db, mapping={}, check_models=True,
                                     fetch_metadata=fetch, license_fallback=ask)
        files = [str(self.source), str(child)]
        self.assertEqual(report['files'], files)
        self.assertEqual([item['file'] for item in report['errors']], [str(broken)])
        self.assertEqual(report['errors'][0]['error'], 'SyntaxError')
        pillow = next(item for item in report['imports'] if item['import'] == 'PIL')
        self.assertEqual([item['file'] for item in pillow['occurrences']], files)
        self.assertEqual([target['import'] for target in asked], ['absent_dependency'])
        self.assertEqual(fetched, {'org/model': 1, 'org/corpus': 1})
        models = report['models']
        self.assertEqual([load['file'] for load in models['loads']], files)
        hits = [item for item in models['findings'] if item['issue'] == 'liagent_conflict'
                and item['asset_id'] == 'dataset:org/corpus@']
        self.assertEqual([models['loads'][hit['load_index']]['file'] for hit in hits], files)

    def test_detected_project_license_is_compared_to_loaded_models(self):
        self.source.write_text(
            'from transformers import AutoModel\n'
            'AutoModel.from_pretrained("org/model")\n', encoding='utf-8',
        )
        (self.root / 'LICENSE').write_text('license text', encoding='utf-8')

        def fetch(kind, identifier, revision):
            return {'cardData': {'license': 'apache-2.0', 'base_model': [], 'datasets': []}}

        cases = [
            ({'status': 'identified', 'license': 'MIT'}, None, None, 'MIT'),
            ({'status': 'identified', 'license': 'MIT'}, ' Apache-2.0 ', None, 'Apache-2.0'),
            ({'status': 'unrecognized'}, None, lambda target: 'MIT', 'MIT'),
            ({'status': 'unrecognized'}, None, None, None),
            ({'status': 'ambiguous', 'licenses': ['MIT', 'Apache-2.0']}, None, None, None),
        ]
        for inspect, source in ((inspect_project, self.root), (inspect_file, self.source)):
            for evidence, override, ask, expected in cases:
                with self.subTest(entry=inspect.__name__, evidence=evidence, override=override):
                    with patch('cli.project_evidence.scancode_expressions',
                               return_value=[evidence]):
                        report = inspect(
                            source, self.db, mapping={}, check_models=True,
                            fetch_metadata=fetch, project_license=override, license_fallback=ask,
                        )
                    comparisons = report['models']['compatibility']['comparisons']
                    self.assertEqual(report['project_license'].get('license'), expected)
                    if expected is None:
                        self.assertEqual(comparisons, [])
                        continue
                    self.assertEqual(len(comparisons), 1)
                    comparison = comparisons[0]
                    self.assertEqual(comparison['downstream_asset_id'], 'project')
                    self.assertEqual(comparison['upstream_asset_id'], 'model:org/model@')
                    self.assertEqual(comparison['downstream']['labels'], [expected])
                    self.assertEqual(comparison['upstream']['labels'], ['apache-2.0'])
                    self.assertEqual(comparison['relation'], 'loads_model')
                    self.assertEqual(comparison['status'],
                                     'compatible' if expected == 'Apache-2.0' else 'conflict')

    def test_cli_accepts_directories(self):
        self.source.write_text('import PIL\n', encoding='utf-8')
        command = [sys.executable, '-m', 'cli', str(self.root), '--db', str(self.db)]
        run = subprocess.run(command, text=True, capture_output=True, check=True)
        report = json.loads(run.stdout)
        self.assertEqual(report['project'], str(self.root))
        self.assertEqual(report['summary']['python_files'], 1)
        self.assertEqual(report['summary']['packages'], 1)
        self.assertEqual([item['type'] for item in report['licenses']], ['project'])
        self.assertEqual(report['conflicts'], [])

    def test_cli_reads_one_line_or_skips_missing_package(self):
        self.source.write_text('import unknown_package\n', encoding='utf-8')
        command = [sys.executable, '-m', 'cli', str(self.source), '--db', str(self.db)]
        for answer, expected in [('MIT\n', [{'source': 'user', 'license': 'MIT'}]),
                                 ('\n', None), ('', None)]:
            with self.subTest(answer=answer):
                run = subprocess.run([*command, '--ask-license'], input=answer,
                                     text=True, capture_output=True, check=True)
                self.assertIn('unknown_package', run.stderr)
                entry = next(item for item in json.loads(run.stdout)['problems']
                             if item['target'] == 'package:unknown_package')
                self.assertEqual(entry.get('user_evidence'), expected[0] if expected else None)
        run = subprocess.run(command, input='', text=True, capture_output=True, check=True)
        self.assertEqual(run.stderr, '')
        entry = next(item for item in json.loads(run.stdout)['problems']
                     if item['target'] == 'package:unknown_package')
        self.assertNotIn('user_evidence', entry)
