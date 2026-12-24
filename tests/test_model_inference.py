"""Regression tests for the model argument inference engines."""
import ast
from importlib.util import find_spec
from pathlib import Path
import sqlite3
import tempfile
from textwrap import dedent
import unittest
from unittest.mock import patch

from cli import build_report, inspect_file, inspect_project
from cli.models import MODEL_ENGINES, model_loads


class ModelFixture(unittest.TestCase):
    engine = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'entry.py'

    def loads(self, text):
        tree = ast.parse(dedent(text).strip())
        before = ast.dump(tree)
        result = list(model_loads(tree, {'transformers', 'spacy'}, self.source, self.root,
                                  model_engine=self.engine))
        self.assertEqual(ast.dump(tree), before)
        return result


class ModelInferenceTests(ModelFixture):
    def test_loader_keeps_standard_behavior_without_astroid(self):
        with patch('cli.model_inference._astroid', return_value=None):
            literal, unknown = self.loads("""
                from transformers import AutoModel as M
                M.from_pretrained('org/base')
                M.from_pretrained(names[0])
            """)
        self.assertEqual(literal['model_id'], 'org/base')
        self.assertEqual(unknown['reason'], 'dynamic_model_id')

    def test_known_values_bypass_inference(self):
        with patch('cli.model_inference._astroid', side_effect=AssertionError):
            load, = self.loads("""
                from transformers import AutoModel as M
                org = 'Org'.lower()
                M.from_pretrained('/'.join([org, 'tiny']))
            """)
        self.assertEqual(load['model_id'], 'org/tiny')
        self.assertNotIn('inferred_by', load)


@unittest.skipUnless(find_spec('astroid'), 'Requires Astroid')
class AstroidTests(ModelFixture):
    engine = 'astroid'

    def test_default_matches_explicit_astroid(self):
        text = """
            from transformers import AutoModel as M
            M.from_pretrained(['org/model'][0])
        """
        explicit = self.loads(text)
        self.engine = None
        self.assertEqual(self.loads(text), explicit)
        self.assertEqual(explicit[0]['inferred_by'], 'astroid')

    def test_class_list_and_loop(self):
        loads = self.loads("""
            from transformers import pipeline
            class Demo:
                '''Docstrings and unrelated methods must not affect the result.'''
                models = ['org/small']
                def other(self):
                    name = 'org/other'
                def generate(self):
                    pipeline('translation', model=self.models[0])
                    for name in self.models:
                        pipeline('translation', name)
        """)
        self.assertEqual([(x['model_id'], x['line']) for x in loads],
                         [('org/small', 8), ('org/small', 10)])
        self.assertTrue(all(x['inferred_by'] == self.engine for x in loads))

    def test_attributes_dict_index_and_same_line_calls(self):
        a, b = self.loads("""
            from transformers import AutoModel as M
            class Config:
                name = 'org/main'
            config = {'other': 'org/next', 'revision': 'v2'}
            M.from_pretrained(Config.name, revision=config['revision']); M.from_pretrained(config['other'])
        """)
        self.assertEqual((a['model_id'], a['requested_revision']), ('org/main', 'v2'))
        self.assertEqual(b['model_id'], 'org/next')
        self.assertLess(a['column'], b['column'])

    def test_imported_constant_is_local_and_never_executes_source(self):
        sibling = self.root / 'settings.py'
        marker = self.root / 'executed'
        for name in ['one', 'two']:
            sibling.write_text(f'open({str(marker)!r}, "w")\nBASE = "org/"\nMODEL = BASE + "{name}"\n')
            load, = self.loads("""
                from transformers import AutoModel as M
                from settings import MODEL as remote
                name = remote
                M.from_pretrained(name)
            """)
            self.assertEqual(load['model_id'], 'org/' + name)
            self.assertFalse(marker.exists())
        sibling.unlink()
        (self.root / 'elsewhere.py').write_text("MODEL = 'org/not-allowed'")
        sibling.symlink_to('elsewhere.py')
        unknown, = self.loads("""
            from transformers import AutoModel as M
            from settings import MODEL
            M.from_pretrained(MODEL)
        """)
        self.assertEqual(unknown['status'], 'unresolved')

    def test_import_alias_and_simple_return(self):
        (self.root / 'settings.py').write_text("MODEL = 'org/from-settings'\n")
        load, = self.loads("""
            from transformers import AutoModel as M
            import settings as cfg
            def select():
                return cfg.MODEL
            M.from_pretrained(select())
        """)
        self.assertEqual((load['status'], load['model_id']), ('resolved', 'org/from-settings'))

    def test_modified_containers_do_not_trigger_lookup_of_original_values(self):
        loads = self.loads("""
            from transformers import AutoModel as M
            values = {'model': 'org/stale'}
            values['model'] = input()
            M.from_pretrained(values['model'])
            class Config:
                name = 'org/before'
            Config.name = input()
            M.from_pretrained(Config.name)
        """)
        self.assertEqual([x['status'] for x in loads], ['unresolved', 'unresolved'])

    def test_uncertain_conditional_or_multi_value_stays_unresolved(self):
        loads = self.loads("""
            from transformers import AutoModel as M
            if switch:
                model = 'org/maybe'
            M.from_pretrained(model)
            for entry in ['org/small', 'org/large']:
                M.from_pretrained(entry)
        """)
        self.assertEqual([x['model_id_candidates'] for x in loads],
                         [['org/maybe'], ['org/large', 'org/small']])
        self.assertTrue(all(x['status'] == 'unresolved' for x in loads))

    def test_lookup_only_for_single_id_with_known_revision(self):
        self.source.write_text(dedent("""
            from transformers import AutoModel as M
            class Settings:
                model = 'org/main'
                versions = ['v1']
            M.from_pretrained(Settings.model, revision=Settings.versions[0])
            def load(name='org/fallback', rev='v2'):
                M.from_pretrained(name)
                M.from_pretrained('org/uncertain', revision=rev)
            M.from_pretrained(Settings.model, **options)
        """))
        db = self.root / 'licenses.sqlite'
        with sqlite3.connect(db) as conn:
            conn.execute('CREATE TABLE packages(name, version, upload_time, "scancode-license", scan_status)')
        fetched = []

        def lookup(*key):
            fetched.append(key)
            return {'cardData': {'license': 'apache-2.0', 'datasets': [], 'base_model': []}}

        scan = inspect_file(self.source, db, check_models=True, mapping={}, project_license='MIT',
                            fetch_metadata=lookup, model_engine=self.engine)
        self.assertEqual(fetched, [('model', 'org/main', 'v1')])
        report = build_report(scan)
        self.assertEqual(len(report['conflicts']), 1)
        self.assertEqual(report['relationships'][0]['inferred_by'], self.engine)
        problems = [p for p in report['problems'] if p['code'] == 'unresolved_reference']
        self.assertEqual(problems[0]['model_id_candidates'], ['org/fallback'])
        self.assertEqual(problems[1]['revision_candidates'], ['v2'])
        self.assertEqual(problems[2]['reason'], 'unresolved_revision')


class EngineSelectionTests(ModelFixture):
    def test_supported_engines_and_empty_project_validation(self):
        self.assertEqual(set(MODEL_ENGINES), {'astroid', 'basic'})
        with self.assertRaisesRegex(ValueError, 'Unknown model engine'):
            inspect_project(self.root, check_models=True, model_engine='unknown')

    def test_basic_uses_only_constant_propagation(self):
        self.engine = 'basic'
        with patch('cli.models.ModelInference', side_effect=AssertionError):
            a, b = self.loads("""
                from transformers import AutoModel as M
                M.from_pretrained('org/' + 'base')
                M.from_pretrained(['org/model'][0])
            """)
        self.assertEqual(a['model_id'], 'org/base')
        self.assertEqual(b['status'], 'unresolved')

    def test_explicit_engines_cannot_silently_fall_back(self):
        self.engine = 'astroid'
        with patch('cli.models._astroid', return_value=None), self.assertRaisesRegex(ValueError, 'Astroid'):
            self.loads("import transformers")
        self.engine = 'unknown'
        with self.assertRaisesRegex(ValueError, 'Unknown model engine'):
            self.loads("import transformers")
