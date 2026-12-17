"""Check direct PyPI imports against SILENCE's directional license matrix."""
import csv
from functools import lru_cache
from pathlib import Path


MATRIX = Path(__file__).with_name('license_rule_data') / 'silence' / 'compatibility.csv'


@lru_cache(maxsize=1)
def matrix():
    """Index by upstream license (row), then downstream license (column)."""
    with MATRIX.open(encoding='utf-8', newline='') as stream:
        reader = csv.reader(stream)
        header = next(reader, [])
        columns = [name.casefold() for name in header[1:]]
        if header[:1] != ['license'] or len(columns) != 63 or len(set(columns)) != 63:
            raise ValueError('Invalid SILENCE license matrix header')
        rows = {}
        for name, *values in reader:
            key = name.casefold()
            if (key in rows or len(values) != len(columns)
                    or not set(values) <= {'0', '1', '2', '1,2'}):
                raise ValueError(f'Invalid SILENCE license matrix row: {name}')
            rows[key] = dict(zip(columns, values))
        if rows.keys() != set(columns):
            raise ValueError('SILENCE license matrix rows and columns differ')
        return rows


def version_licenses(version):
    """Keep distinct declarations and detections for this release only."""
    evidence = [version.get('user_evidence', {}).get('license')]
    for row in version.get('license_results', []):
        evidence.append(row.get('license_expression'))
        if row['scan_status'] == 'detected':
            evidence.append(row['scancode-license'])
    labels = {}
    for value in evidence:
        if value and value.strip():
            labels.setdefault(value.strip().casefold(), value.strip())
    return list(labels.values())


def compare_package(entry, project_license):
    result = {'method': 'silence', 'status': 'not_evaluated',
              'downstream_license': project_license, 'upstream_license': None}
    versions = entry['version_evidence']
    if len(versions) != 1 or 'version' not in versions[0]:
        return result
    labels = version_licenses(versions[0])
    if len(labels) > 1:
        return dict(result, license_candidates=labels)
    if not labels:
        return result
    result['upstream_license'] = labels[0]
    upstream = matrix().get(labels[0].casefold())
    if upstream is None:
        return dict(result, reason='rule_missing')
    if not project_license:
        return result
    value = upstream.get(project_license.strip().casefold())
    if value is not None:
        result.update(matrix_value=value, status='conflict' if value == '0' else 'compatible')
    return result
