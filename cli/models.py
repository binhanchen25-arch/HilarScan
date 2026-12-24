"""Inspect Hugging Face model calls and the assets disclosed in their cards."""
import ast
from collections import deque
from http.client import HTTPException
import json
import re
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from .evidence import supplied_license
from .license_rules import compare_licenses
from .model_inference import ModelInference, _astroid
from .static_values import UNKNOWN, StaticCalls, static_value


HUB = 'https://huggingface.co'
# First eight library rows of LiAgent v4.0, data/metadata/List of signatures
# in huggingface.xlsx. Positions are zero-based and refer to the model, not the task.
SIGNATURES = {
    ('spacy', 'load'): (0, 'name'),
    ('transformers', 'from_pretrained'): (0, 'pretrained_model_name_or_path'),
    ('transformers', 'pipeline'): (1, 'model'),
    ('allennlp', 'from_path'): (0, 'archive_path'),
    ('asteroid', 'from_pretrained'): (0, 'pretrained_model_conf_or_path'),
    ('espnet2', 'from_pretrained'): (0, 'model_tag'),
    ('nemo', 'from_pretrained'): (0, 'model_name'),
    ('paddlenlp', 'from_pretrained'): (0, 'pretrained_model_name_or_path'),
    ('pyannote', 'from_pretrained'): (0, 'checkpoint'),
    ('diffusers', 'from_pretrained'): (0, 'pretrained_model_name_or_path'),
    ('peft', 'from_pretrained'): (1, 'model_id'),
}
LIBRARIES = {library for library, _ in SIGNATURES}
MAX_DEPTH = 8
MAX_ASSETS = 64
REPO_ID = re.compile(r'[\w.-]+(?:/[\w.-]+)?', re.ASCII)
SPACY_PACKAGE = re.compile(r'[a-z]{2,3}_(?:core|dep|ent|sent)_[a-z_]+')
HUB_ARCHIVE = re.compile(r'https://huggingface\.co/([^/]+/[^/]+)/resolve/([\w.-]+)/.+', re.ASCII)


def is_model_loader(library, name):
    if library == 'peft':
        return name.startswith(('PeftModel', 'AutoPeftModel')) or name == 'PeftMixedModel'
    if library == 'diffusers':
        return ('Pipeline' in name or name.endswith('Model')
                or name in {'AutoencoderKL', 'AutoencoderTiny', 'VQModel'})
    return (name.startswith(('AutoModel', 'TFAutoModel', 'FlaxAutoModel'))
            or 'Model' in name and not name.endswith('Output')
            or re.search(r'For[A-Z]', name) is not None
            or name.endswith(('LMHead', 'EncoderDecoder')))


def repo_id(value):
    return (isinstance(value, str) and len(value) <= 193 and REPO_ID.fullmatch(value)
            and all(len(part) <= 96 and part.strip('.-') == part and '..' not in part
                    and '--' not in part for part in value.split('/'))
            and not value.endswith('.git'))


def loader_signature(path):
    library, method = path[0], path[-1]
    signature = SIGNATURES.get((library, method))
    if not signature:
        return None
    if library == 'spacy' and len(path) != 2:
        return None
    if method == 'pipeline' and path[1:-1] not in ([], ['pipelines']):
        return None
    if method == 'from_pretrained' and library in {'transformers', 'diffusers', 'peft'}:
        if len(path) < 3 or not is_model_loader(library, path[-2]):
            return None
        if library == 'peft' and path[-2].startswith('AutoPeftModel'):
            return 0, 'pretrained_model_name_or_path'
    if library == 'paddlenlp' and path[-2].endswith(('Config', 'Tokenizer', 'Processor')):
        return None
    return signature


def argument(node, keywords, position, name):
    if name in keywords:
        return keywords[name]
    if position is not None and len(node.args) > position:
        if any(isinstance(a, ast.Starred) for a in node.args[:position + 1]):
            return UNKNOWN
        return node.args[position]
    return UNKNOWN if None in keywords else None


def model_reference(library, value, revision, bases):
    """Translate known package and archive references without following arbitrary URLs."""
    if not isinstance(value, str):
        return value, revision
    tag = None
    if library == 'spacy' and repo_id(value) and SPACY_PACKAGE.fullmatch(value):
        if not any((base / value).exists() for base in bases):
            value = 'spacy/' + value
    elif library == 'pyannote' and '@' in value:
        value, tag = value.split('@', 1)
    elif library == 'allennlp':
        archive = HUB_ARCHIVE.fullmatch(value)
        if archive:
            value, tag = archive.groups()
    if tag is not None:
        revision = tag if revision is None or tag == revision else UNKNOWN
    return value, revision


def valid_reference(library, value, bases):
    return (repo_id(value) and not any((base / value).exists() for base in bases)
            and (library != 'spacy' or '/' in value)
            and not value.endswith(('.tar.gz', '.ckpt', '.pt', '.nemo', '.safetensors')))


MODEL_ENGINES = ('astroid', 'basic')


def validate_model_engine(model_engine):
    # Unspecified preserves the optional Astroid fallback of existing callers.
    if model_engine is not None and model_engine not in MODEL_ENGINES:
        raise ValueError(f'Unknown model engine {model_engine!r}')
    if model_engine == 'astroid' and _astroid() is None:
        raise ValueError('The astroid engine requires Astroid')


def model_loads(tree, external, source, root, *, model_engine=None):
    validate_model_engine(model_engine)
    libraries = LIBRARIES.intersection(external)
    if not libraries:
        return
    loads = []
    bases = {root, source.parent}
    inference = None if model_engine == 'basic' else ModelInference(tree, source)

    def collect(node, loader, env):
        path = loader.split('.')
        signature = loader_signature(path)
        if signature is None:
            return
        library = path[0]
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        evidence = {}

        def resolve(position, name, field):
            expr = argument(node, keywords, position, name)
            if expr is None or expr is UNKNOWN:
                return expr
            value = static_value(expr, env)
            if value is not UNKNOWN or inference is None:
                return value
            choices, certain = inference.strings(expr)
            if certain:
                evidence['inferred_by'] = 'astroid'
                return choices[0]
            if field == 'model_id':
                choices = [item for item in choices if valid_reference(library, item, bases)]
            if choices:
                evidence['inferred_by'] = 'astroid'
                evidence[field + '_candidates'] = choices
            return UNKNOWN

        value = resolve(*signature, 'model_id')
        revision = resolve(1 if library == 'pyannote' else None, 'revision', 'revision')
        value, revision = model_reference(library, value, revision, bases)
        load = {
            'file': str(source), 'line': node.lineno, 'column': node.col_offset + 1,
            'loader': loader, 'model_id': value if isinstance(value, str) else None,
            'requested_revision': revision if isinstance(revision, str) else None,
            'status': 'unresolved', **evidence,
        }
        if not isinstance(value, str):
            load['reason'] = 'dynamic_model_id'
        elif not valid_reference(library, value, bases):
            load['reason'] = 'local_path_or_invalid_model_id'
        elif revision is not None and (not isinstance(revision, str)
                                       or not revision.strip().strip('.')):
            load['reason'] = 'unresolved_revision'
        else:
            load['status'] = 'resolved'
        loads.append(load)

    StaticCalls(tree, libraries, collect).visit(tree)
    yield from sorted(loads, key=lambda load: (load['line'], load['column']))


def hub_metadata(kind, identifier, revision):
    url = f'{HUB}/api/{kind}s/{quote(identifier, safe="/")}'
    if revision is not None:
        url += f'/revision/{quote(revision, safe="")}'
    with urlopen(url, timeout=8) as response:
        return json.load(response)


def strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return []


def asset_id(key):
    kind, identifier, revision = key
    return f'{kind}:{identifier}@{revision or ""}'


def asset_url(kind, identifier, revision):
    prefix = 'datasets/' if kind == 'dataset' else ''
    url = f'{HUB}/{prefix}{quote(identifier, safe="/")}'
    if revision:
        url += f'/tree/{quote(revision, safe="")}'
    return url


def license_evidence(asset, card, metadata, ask):
    declared = {label.strip() for label in strings(card.get('license')) if label.strip()}
    tags = {tag[8:].strip() for tag in strings(metadata.get('tags'))
            if tag.startswith('license:') and tag[8:].strip()}
    link = card.get('license_link')
    link = link.strip() if isinstance(link, str) else ''
    evidence = []
    card_labels = {label.casefold() for label in declared}
    tag_labels = {label for label in tags if label.casefold() not in card_labels}
    for source, labels in (('hub_card', declared), ('hub_tag', tag_labels)):
        for label in sorted(labels):
            record = {'source': source, 'license': label, 'url': asset['source_url']}
            if label.casefold() == 'other' and link:
                record['license_link'] = link
            evidence.append(record)
    if declared and tags and card_labels != {label.casefold() for label in tags}:
        asset['issues'].append('license_metadata_disagrees')
    if len({record['license'].casefold() for record in evidence}) > 1:
        asset['issues'].append('multiple_license_labels')
    if any(record['license'].casefold() == 'other' for record in evidence):
        asset['issues'].append('custom_license_needs_review')
    if not any(record['license'].casefold() not in {'other', 'unknown', 'noassertion'}
               or record.get('license_link') for record in evidence):
        answer = supplied_license(ask, {
            'kind': asset['kind'], 'id': asset['repo_id'],
            'revision': asset['requested_revision'], 'source_url': asset['source_url'],
        })
        if answer:
            evidence.append(answer)
        if not answer or 'license' not in answer:
            asset['issues'].append('license_missing')
    return evidence


def upstream_assets(card, asset):
    if asset['kind'] != 'model' or asset['status'] != 'found':
        return
    for field, kind in (('base_model', 'model'), ('datasets', 'dataset')):
        raw = card.get(field)
        if raw is None:
            asset['issues'].append(f'{field}_not_disclosed')
            continue
        ids = strings(raw)
        if (not isinstance(raw, (str, list)) or isinstance(raw, list) and len(raw) != len(ids)
                or any(not repo_id(identifier) for identifier in ids)):
            asset['issues'].append(f'invalid_{field}_reference')
        relation = card.get('base_model_relation') if field == 'base_model' else 'trained_on'
        if not isinstance(relation, str) or not relation.strip():
            relation = field
        for identifier in dict.fromkeys(ids):
            if repo_id(identifier):
                yield (kind, identifier, None), relation, field


def inspect_asset(key, ask, fetch):
    kind, identifier, revision = key
    asset = {'id': asset_id(key), 'kind': kind, 'repo_id': identifier,
             'requested_revision': revision, 'commit': None, 'status': 'found',
             'issues': []}
    try:
        metadata = fetch(kind, identifier, revision)
        if not isinstance(metadata, dict):
            raise ValueError('Expected a Hub metadata object')
    except HTTPError as error:
        metadata = {}
        asset['http_status'] = error.code
        asset['status'] = 'unavailable'
    except (OSError, HTTPException, ValueError):
        metadata = {}
        asset['status'] = 'unavailable'
    if asset['status'] == 'unavailable':
        asset['issues'].append('metadata_unavailable')
    commit = metadata.get('sha')
    if isinstance(commit, str) and commit:
        asset['commit'] = commit
    asset['source_url'] = asset_url(kind, identifier, asset['commit'] or revision)
    card = metadata.get('cardData')
    card = card if isinstance(card, dict) else {}
    asset['licenses'] = license_evidence(asset, card, metadata, ask)
    return asset, card


def add_comparison_finding(findings, index, path, key, comparisons):
    comparison = comparisons.get(key)
    if comparison is not None and comparison['status'] != 'compatible':
        findings.append({
            'load_index': index, 'asset_id': key[1], 'path': path,
            'issue': 'liagent_' + comparison['status'], 'compatibility': comparison,
        })


def trace_findings(loads, assets, outgoing, flagged, comparisons):
    findings = []
    for index, load in enumerate(loads):
        root = load.get('asset_id')
        if root is None:
            findings.append({'load_index': index, 'path': [], 'issue': load['reason']})
            continue
        add_comparison_finding(findings, index, [], ('project', root), comparisons)
        pending = deque([(root, [])])
        visited = set()
        while pending:
            identifier, path = pending.popleft()
            if identifier in visited:
                continue
            visited.add(identifier)
            location = {'load_index': index, 'asset_id': identifier, 'path': path}
            asset = assets[identifier]
            findings.extend(dict(location, issue=issue) for issue in asset['issues'])
            findings.extend(
                dict(location, issue='license_flagged', evidence=record)
                for record in asset['licenses'] if record.get('license', '').casefold() in flagged
            )
            for edge in outgoing.get(identifier, ()):
                next_path = [*path, edge]
                if edge['status'] == 'traversal_limit':
                    findings.append({'load_index': index, 'asset_id': edge['target'],
                                     'path': next_path, 'issue': 'traversal_limit'})
                else:
                    add_comparison_finding(findings, index, next_path,
                                           (identifier, edge['target']), comparisons)
                    pending.append((edge['target'], next_path))
    return findings


def inspect_models(loads, flagged, ask, fetch, project_license):
    queue = deque()
    for load in loads:
        if load['status'] == 'resolved':
            key = ('model', load['model_id'], load['requested_revision'])
            load['asset_id'] = asset_id(key)
            queue.append((key, 0))
    seen, assets, outgoing = set(), {}, {}
    relationships = []
    truncated = False
    while queue:
        key, depth = queue.popleft()
        if key in seen:
            continue
        seen.add(key)
        if depth > MAX_DEPTH or len(assets) >= MAX_ASSETS:
            truncated = True
            continue
        asset, card = inspect_asset(key, ask, fetch)
        assets[asset['id']] = asset
        for target, relation, field in upstream_assets(card, asset):
            edge = {'source': asset['id'], 'target': asset_id(target), 'relation': relation,
                    'field': field, 'source_url': asset['source_url'], 'revision_pinned': False,
                    'status': 'recorded'}
            relationships.append(edge)
            outgoing.setdefault(asset['id'], []).append(edge)
            queue.append((target, depth + 1))

    for load in loads:
        if load.get('asset_id') and load['asset_id'] not in assets:
            load.update(status='unresolved', reason='traversal_limit')
            del load['asset_id']
    comparisons = {}
    for edge in relationships:
        if edge['target'] not in assets:
            edge['status'] = 'traversal_limit'
            continue
        downstream, upstream = edge['source'], edge['target']
        comparisons[downstream, upstream] = dict(
            compare_licenses(assets[downstream]['licenses'], assets[upstream]['licenses']),
            downstream_asset_id=downstream, upstream_asset_id=upstream,
            relation=edge['relation'],
        )

    if project_license:
        for identifier in dict.fromkeys(load['asset_id'] for load in loads if 'asset_id' in load):
            comparisons['project', identifier] = dict(
                compare_licenses([{'license': project_license}], assets[identifier]['licenses']),
                downstream_asset_id='project', upstream_asset_id=identifier, relation='loads_model',
            )
    return {
        'loads': loads, 'assets': list(assets.values()), 'relationships': relationships,
        'findings': trace_findings(loads, assets, outgoing, flagged, comparisons),
        'compatibility': {'method': 'liagent_rq3',
                          'comparisons': list(comparisons.values())},
        'truncated': truncated,
    }
