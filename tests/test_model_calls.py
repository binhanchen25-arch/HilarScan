import ast
from pathlib import Path
import tempfile
from textwrap import dedent
import unittest

from cli.licenses import collect_imports
from cli.models import model_loads


class ModelCallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def loads(self, text):
        path = self.root / 'sample.py'
        tree = ast.parse(dedent(text).strip())
        imports, _ = collect_imports(path, self.root, tree=tree)
        return list(model_loads(tree, imports, path, self.root))

    def resolved(self, text):
        loads = self.loads(text)
        self.assertTrue(all(c['status'] == 'resolved' for c in loads), loads)
        return [(c['model_id'], c['requested_revision']) for c in loads]

    def test_first_eight_signature_rows_and_aliases(self):
        result = self.resolved("""
            import spacy as nlp
            from transformers import AutoModel as M, pipeline as make
            from allennlp.predictors.predictor import Predictor
            from asteroid.models import ConvTasNet
            from espnet2.bin.asr_inference import Speech2Text as Recognizer
            import nemo.collections.asr as asr
            from paddlenlp.transformers import BertModel
            from pyannote.audio import Pipeline
            nlp.load(name='en_core_web_sm')
            M.from_pretrained(pretrained_model_name_or_path='org/bert')
            make('translation', 'org/translation')
            make(task='summarization', model='org/t5', revision='v1')
            Predictor.from_path(archive_path='org/allen')
            ConvTasNet.from_pretrained(pretrained_model_conf_or_path='org/split')
            Recognizer.from_pretrained(model_tag='org/asr')
            asr.models.ASRModel.from_pretrained(model_name='org/speech')
            BertModel.from_pretrained(pretrained_model_name_or_path='org/paddle')
            Pipeline.from_pretrained(checkpoint='org/speaker', revision='v2')
            Pipeline.from_pretrained('org/other@v3')
        """)
        self.assertEqual(result, [
            ('spacy/en_core_web_sm', None), ('org/bert', None), ('org/translation', None),
            ('org/t5', 'v1'), ('org/allen', None), ('org/split', None), ('org/asr', None),
            ('org/speech', None), ('org/paddle', None), ('org/speaker', 'v2'), ('org/other', 'v3'),
        ])

    def test_constant_propagation_and_string_expressions(self):
        self.assertEqual(self.resolved("""
            from transformers import AutoModel as M
            org: str = 'Org'.lower()
            model = alias = 'demo'
            rev = 'v'
            rev += '1'
            number = 2
            M.from_pretrained(org + '/' + alias, revision=rev)
            M.from_pretrained(f'{org}/{model}-{number}', revision=f'v{number}')
            M.from_pretrained('{0}/{suffix}'.format(org, suffix='t5'))
            M.from_pretrained('{}/{}'.format(org, model))
            M.from_pretrained('%s/bert-%d' % (org, number))
            M.from_pretrained('/'.join([org, 'tiny']))
            model = 'new'
            M.from_pretrained('org/' + model)
            M.from_pretrained('org/' + alias)
        """), [
            ('org/demo', 'v1'), ('org/demo-2', 'v2'), ('org/t5', None), ('org/demo', None),
            ('org/bert-2', None), ('org/tiny', None), ('org/new', None), ('org/demo', None),
        ])

    def test_preserve_peft_and_diffusers_positions(self):
        self.assertEqual(self.resolved("""
            from peft import PeftModel, AutoPeftModel
            from diffusers import StableDiffusionPipeline as P
            org = 'org/'
            PeftModel.from_pretrained(base, org + 'adapter')
            AutoPeftModel.from_pretrained(org + 'auto')
            P.from_pretrained(org + 'paint')
        """), [('org/adapter', None), ('org/auto', None), ('org/paint', None)])

    def test_unpack_and_hub_archive(self):
        self.assertEqual(self.resolved("""
            from allennlp.predictors import Predictor
            model, owner = 'voice', 'org'
            owner, model = model, owner
            archive = f'https://huggingface.co/{model}/{owner}/resolve/v2/model.tar.gz'
            Predictor.from_path(archive)
        """), [('org/voice', 'v2')])

    def test_escaped_names_and_excessive_strings_are_not_looked_up(self):
        calls = self.loads("""
            from transformers import AutoModel
            import spacy
            name = 'org/first'
            def change():
                global name
                name = input()
            change()
            AutoModel.from_pretrained(name)
            part = 'abcdefghijklmnop'
            part += part
            part += part
            part += part
            part += part
            spacy.load('en_core_' + part)
            part += part
            part += part
            AutoModel.from_pretrained(part + part)
        """)
        self.assertEqual([c['reason'] for c in calls], [
            'dynamic_model_id', 'local_path_or_invalid_model_id', 'dynamic_model_id',
        ])

    def test_scope_and_order(self):
        calls = self.loads("""
            from transformers import AutoModel as M
            name = 'org/global'
            def build(name='org/default'):
                M.from_pretrained(name)
            def another():
                M.from_pretrained(name)
                name = 'org/local'
                M.from_pretrained(name)
            def inner():
                from transformers import pipeline as run
                run('translation', model=name)
            class C:
                name = 'org/class'
                def load(self):
                    M.from_pretrained(name)
            M.from_pretrained(defined_later)
            defined_later = 'org/later'
            M.from_pretrained(name)
            copy = name
            del copy
            M.from_pretrained(copy)
        """)
        self.assertEqual([c['model_id'] for c in calls],
                         [None, None, 'org/local', 'org/global', 'org/global', None, 'org/global', None])

    def test_control_flow_cannot_leak_uncertain_values(self):
        calls = self.loads("""
            from transformers import AutoModel as M
            value = 'org/first'
            if enabled:
                value = 'org/second'
            M.from_pretrained(value)
            if flag:
                value = 'org/common'
            else:
                value = 'org/common'
            M.from_pretrained(value)
            for value in names:
                M.from_pretrained(value)
            M.from_pretrained(value)
            value = 'org/final'
            [M.from_pretrained(value) for value in names]
            M.from_pretrained(value)
            try:
                value = get_name()
            except Exception:
                pass
            M.from_pretrained(value)
        """)
        self.assertEqual([c['model_id'] for c in calls],
                         [None, 'org/common', None, None, None, 'org/final', None])

    def test_dynamic_or_malformed_expressions_stay_unresolved(self):
        calls = self.loads("""
            from transformers import AutoModel as M, pipeline
            import os
            value = os.environ['MODEL']
            pipeline('text-generation')
            M.from_pretrained(f'org/{value}')
            M.from_pretrained('org/{}'.format(value))
            M.from_pretrained('org/{bad.field}'.format(bad='test'))
            M.from_pretrained('org/{:9999999999}'.format('test'))
            M.from_pretrained('org/%9999999999s' % 'test')
            M.from_pretrained('org/%d' % 'test')
            M.from_pretrained('org/{'.format('test'))
            M.from_pretrained('/'.join(['org', value]))
            M.from_pretrained('org/safe', revision=value)
            M.from_pretrained('org/safe', **options)
        """)
        self.assertEqual([c['reason'] for c in calls],
                         ['dynamic_model_id'] * 9 + ['unresolved_revision'] * 2)

    def test_no_unrelated_imports_or_rebound_loaders(self):
        (self.root / 'spacy.py').touch()
        self.assertEqual(self.loads("""
            import spacy
            from unrelated import Pipeline
            import transformers as t
            spacy.load('en_core_web_sm')
            Pipeline.from_pretrained('org/unrelated')
            t.AutoTokenizer.from_pretrained('org/tokenizer')
            def f(t):
                t.pipeline(model='org/shadowed')
            t = other
            t.pipeline(model='org/not-transformers')
        """), [])

    def test_rebound_global_is_not_propagated_into_a_closure(self):
        calls = self.loads("""
            import transformers as t
            name = 'org/before'
            def f():
                t.pipeline(model=name)
            name = read_user_input()
        """)
        self.assertEqual(calls[0]['reason'], 'dynamic_model_id')

    def test_local_paths_and_external_archives_stay_local(self):
        (self.root / 'en_core_web_sm').mkdir()
        calls = self.loads("""
            import spacy
            from allennlp.predictors import Predictor
            from transformers import AutoModel
            name = 'en_core_web_sm'
            spacy.load(name)
            Predictor.from_path('https://example.org/model.tar.gz')
            AutoModel.from_pretrained('./' + name)
        """)
        self.assertEqual([c['reason'] for c in calls], ['local_path_or_invalid_model_id'] * 3)
