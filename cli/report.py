"""Build the compact JSON report from collected scan evidence."""
import json
from pathlib import Path

from .license_rules import asset_license, profiles
from .project_evidence import normalize
from .silence import matrix


MODEL_PROBLEMS = {
    'base_model_not_disclosed': ('base_model_not_disclosed', '模型卡未披露基础模型。'),
    'datasets_not_disclosed': ('datasets_not_disclosed', '模型卡未披露训练数据集。'),
    'invalid_base_model_reference': ('unresolved_reference', '基础模型引用无法完整解析。'),
    'invalid_datasets_reference': ('unresolved_reference', '训练数据集引用无法完整解析。'),
    'metadata_unavailable': ('scan_error', 'Hugging Face 元数据查询失败。'),
}


def relative_path(path, root):
    try:
        return str(Path(path).relative_to(root))
    except ValueError:
        return str(path)


def package_problems(entry, locations):
    """Retain package lookup gaps without exporting package license records."""
    common = {'target': 'package:' + entry['import'], 'locations': locations}
    evidence = entry.get('license_evidence', [])
    versions = entry['version_evidence']
    manual = [item for item in evidence if item.get('source') == 'user']
    manual.extend(item['user_evidence'] for item in versions if item.get('user_evidence'))
    if manual:
        common['user_evidence'] = manual[0]
    if entry['status'] == 'not_found':
        return [dict(common, code='package_not_found', message='本地库未收录候选包。')]
    problems = []
    for version in versions:
        status = version['status']
        detail = dict(common, target='package:' + version['package'])
        if 'version' in version:
            detail['version'] = version['version']
        supplied = version.get('user_evidence', {})
        if supplied:
            detail['user_evidence'] = supplied
        if status == 'version_not_in_catalog':
            problems.append(dict(detail, code='version_not_found', message='本地库未收录目标包版本。'))
        elif status == 'ambiguous':
            problems.append(dict(detail, code='unresolved_reference', message='依赖版本存在多个候选。'))
        elif status == 'version_unknown':
            problems.append(dict(detail, code='version_unknown', message='未能确定依赖的实际版本。'))
        elif status == 'license_missing' and not supplied.get('license'):
            problems.append(dict(detail, code='license_missing', message='目标包版本的许可证尚未确定。'))
    if len(entry['candidate_packages']) > 1:
        problems.append(dict(common, code='unresolved_reference', message='导入名对应多个候选发行包。'))
    return problems


def report_packages(scan, root, problems):
    """Combine import sites for each conflicting distribution and release."""
    conflicts = {}
    project_license = scan['project_license'].get('license')
    if scan['imports'] and project_license and project_license.casefold() not in matrix():
        problems.append({'target': 'project', 'code': 'rule_missing',
                         'message': 'SILENCE 矩阵未收录项目许可证。'})
    for entry in scan['imports']:
        locations = [
            {'file': relative_path(item.get('file', scan['source']), root), 'line': item['line']}
            for item in entry['occurrences']
        ]
        problems.extend(package_problems(entry, locations))
        comparison = entry['compatibility']
        if comparison['status'] == 'compatible':
            continue
        if len(entry['version_evidence']) != 1 or 'version' not in entry['version_evidence'][0]:
            continue
        version, = entry['version_evidence']
        name = version['package']
        detail = {'target': 'package:' + name, 'version': version['version'], 'locations': locations}
        if comparison.get('license_candidates'):
            problems.append(dict(detail, code='unresolved_reference',
                                 licenses=comparison['license_candidates'],
                                 message='目标包版本的许可证证据不一致。'))
        elif comparison.get('reason') == 'rule_missing':
            problems.append(dict(detail, code='rule_missing', license=comparison['upstream_license'],
                                 message='SILENCE 矩阵未收录该依赖许可证。'))
        elif comparison['status'] == 'conflict':
            key = (normalize(name), version['version'])
            conflict = conflicts.setdefault(key, {
                'downstream': 'project', 'upstream': detail['target'], 'version': version['version'],
                'method': comparison['method'], 'matrix_value': comparison['matrix_value'],
                'downstream_license': comparison['downstream_license'],
                'upstream_license': comparison['upstream_license'], 'locations': [],
            })
            for location, occurrence in zip(locations, entry['occurrences']):
                conflict['locations'].append({**location, 'import': occurrence['import']})
    return conflicts.values()


def conflict_locations(models, root):
    """Group the scanner's per-call traces by the exact conflicting edge."""
    locations = {}
    for finding in models.get('findings', []):
        if finding['issue'] != 'liagent_conflict':
            continue
        comparison = finding['compatibility']
        pair = (comparison['downstream_asset_id'], comparison['upstream_asset_id'])
        load = models['loads'][finding['load_index']]
        # trace_findings starts at the loaded model, after the project edge.
        path = ['project', load['asset_id']]
        path.extend(edge['target'] for edge in finding['path'])
        locations.setdefault(pair, []).append({
            'file': relative_path(load['file'], root), 'line': load['line'],
            'column': load['column'], 'loader': load['loader'], 'path': path,
        })
    return locations


def build_report(scan):
    """Return project/model licenses, lineage, package and model conflicts, and gaps."""
    root = Path(scan['project_root'])
    project = scan['project_license']
    models = scan.get('models', {})
    assets = models.get('assets', [])
    problems, relationships, conflicts = [], [], []
    project_source = [relative_path(item['file'], root) for item in project['files']]
    supplied = project.get('user_evidence')
    if supplied:
        project_source = [supplied.get('url', 'user')]
    licenses = [{
        'id': 'project', 'type': 'project', 'name': root.name,
        'license': project.get('license'), 'source': project_source,
    }]
    if not project.get('license'):
        problems.append({
            'target': 'project', 'code': 'license_missing',
            'message': '项目许可证尚未确定，请补充许可证标识或来源链接。',
        })
    for item in project['files']:
        if item.get('status') in {'unreadable', 'scanner_unavailable', 'scan_error'}:
            problems.append({
                'target': 'project', 'code': 'scan_error',
                'file': relative_path(item['file'], root),
                'message': item.get('error', '许可证扫描器不可用或文件无法读取。'),
            })
    if project['status'] == 'unreadable':
        problems.append({'target': 'project', 'code': 'scan_error', 'message': project['error']})

    _, rules = profiles()
    if project.get('license') and models and project['license'].casefold() not in rules:
        problems.append({'target': 'project', 'code': 'rule_missing', 'message': '规则库未收录项目许可证。'})
    for asset in assets:
        evidence = asset['licenses']
        identified = asset_license(evidence)
        label = identified['labels'][0] if identified['status'] == 'identified' else None
        sources = [item.get('license_link') or item.get('url') or item['source'] for item in evidence]
        licenses.append({
            'id': asset['id'], 'type': asset['kind'], 'name': asset['repo_id'],
            'license': label, 'source': list(dict.fromkeys(sources)) or [asset['source_url']],
        })
        if label is None:
            problems.append({'target': asset['id'], 'code': 'license_missing',
                             'message': '许可证缺失或声明不一致，请补充确认。'})
        elif label.casefold() not in rules:
            problems.append({'target': asset['id'], 'code': 'rule_missing',
                             'message': '已取得许可证，但规则库没有对应条款。'})
        for issue in asset['issues']:
            if issue in MODEL_PROBLEMS:
                code, message = MODEL_PROBLEMS[issue]
                problems.append({'target': asset['id'], 'code': code, 'message': message})
            elif issue == 'custom_license_needs_review':
                problems.append({'target': asset['id'], 'code': 'custom_license_needs_review',
                                 'message': '自定义许可证需要确认具体条款。'})

    for load in models.get('loads', []):
        location = {'file': relative_path(load['file'], root), 'line': load['line']}
        for key in ('inferred_by', 'model_id_candidates', 'revision_candidates'):
            if key in load:
                location[key] = load[key]
        if load.get('asset_id'):
            relationships.append(dict(location, downstream='project', upstream=load['asset_id'],
                                      type='loads_model'))
        else:
            message = '模型调用无法解析或追溯已达到上限。'
            if 'model_id_candidates' in load or 'revision_candidates' in load:
                message = '模型或版本存在候选值，需确认实际参数，未查询候选项。'
            problems.append(dict(location, target='project', code='unresolved_reference',
                                 message=message, reason=load['reason']))
    for edge in models.get('relationships', []):
        relationships.append({'downstream': edge['source'], 'upstream': edge['target'],
                              'type': edge['relation']})
        if edge['status'] == 'traversal_limit':
            problems.append({'target': edge['target'], 'code': 'traversal_limit',
                             'message': '追溯达到深度或对象数量上限，此对象尚未查询。'})

    locations = conflict_locations(models, root)
    for comparison in models.get('compatibility', {}).get('comparisons', []):
        if comparison['status'] == 'conflict':
            downstream = comparison['downstream_asset_id']
            upstream = comparison['upstream_asset_id']
            conflicts.append({
                'downstream': downstream, 'upstream': upstream,
                'locations': locations.get((downstream, upstream), []),
                'terms': [{'name': term['term'], 'downstream': term['downstream'],
                           'upstream': term['upstream']} for term in comparison['conflicts']],
            })
    for finding in models.get('findings', []):
        if finding['issue'] == 'license_flagged':
            problems.append({'target': finding['asset_id'], 'code': 'license_flagged',
                             'message': '许可证命中用户指定的关注名单。'})
    conflicts.extend(report_packages(scan, root, problems))
    for error in scan.get('errors', []):
        problem = {'target': 'project', 'code': 'scan_error',
                   'file': relative_path(error['file'], root), 'message': error['message']}
        if 'line' in error:
            problem['line'] = error['line']
        problems.append(problem)

    problems = list({json.dumps(item, sort_keys=True, ensure_ascii=False): item
                     for item in problems}.values())
    return {
        'project': str(root),
        'summary': {
            'python_files': len(scan.get('files', [scan['source']])),
            'packages': len(scan['imports']),
            'packages_checked': sum(item['compatibility']['status'] != 'not_evaluated'
                                    for item in scan['imports']),
            'models': sum(asset['kind'] == 'model' for asset in assets),
            'datasets': sum(asset['kind'] == 'dataset' for asset in assets),
            'conflicts': len(conflicts), 'problems': len(problems),
        },
        'licenses': licenses, 'relationships': relationships,
        'conflicts': conflicts, 'problems': problems,
    }
