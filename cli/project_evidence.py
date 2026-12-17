"""Project license discovery and evidence for concrete dependency versions."""
from importlib import metadata, util
import json
from pathlib import Path
import re
import subprocess
import sys

from .evidence import supplied_license


ROOT = Path(__file__).resolve().parents[1]
LICENSE_NAMES = re.compile(r'(?:license|licence|copying)(?:\.(?:txt|md|rst))?', re.I)
PIN = re.compile(
    r'([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[\w., -]+\])?\s*==\s*'
    r'([0-9][A-Za-z0-9.+!_-]*)(?:\s+--hash=\S+)*'
)


def normalize(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def requirements_pins(root):
    path = root / 'requirements.txt'
    if path.is_symlink() or not path.is_file():
        return {}
    pins = {}
    # Combine pip's line continuations before discarding standalone options.
    text = re.sub(r'\\\r?\n', ' ', path.read_text(encoding='utf-8-sig'))
    for line in text.splitlines():
        match = PIN.fullmatch(line.split('#', 1)[0].strip())
        if match:
            name, version = match.groups()
            pins.setdefault(normalize(name), set()).add(version)
    return pins


def package_versions(candidate, pins):
    if pins:
        return sorted(pins), 'requirements.txt'
    try:
        return [metadata.version(candidate)], 'installed_environment'
    except metadata.PackageNotFoundError:
        return [], None


def inspect_dependency_version(db, candidate, spellings, pins, has_declaration):
    versions, source = package_versions(candidate, pins)
    result = {'package': candidate, 'version_source': source}
    if len(versions) != 1:
        return dict(result, status='ambiguous' if versions else 'version_unknown', versions=versions)

    version = versions[0]
    rows = []
    declaration = 'license_expression' if has_declaration else 'NULL AS license_expression'
    for name in {name.casefold(): name for name in sorted(spellings)}.values():
        rows.extend(dict(row) for row in db.execute(f'''
            SELECT DISTINCT name, version, "scancode-license", scan_status, {declaration}
            FROM packages WHERE name COLLATE NOCASE = ? AND version = ?
            ORDER BY name, scan_status, "scancode-license", license_expression
        ''', (name, version)))
    identified = any(
        (row['license_expression'] or '').strip()
        or row['scan_status'] == 'detected' and row['scancode-license']
        for row in rows
    )
    status = 'found' if identified else 'license_missing' if rows else 'version_not_in_catalog'
    return dict(result, version=version, status=status, license_results=rows)


def scancode_expressions(texts):
    python = (Path(sys.executable) if util.find_spec('licensedcode') is not None
              else ROOT / 'data' / 'scancode' / 'bin' / 'python')
    if not python.is_file():
        return [{'status': 'scanner_unavailable'} for _ in texts]
    try:
        run = subprocess.run(
            [str(python), '-m', 'cli.scancode_project'], cwd=ROOT, capture_output=True,
            input=json.dumps(texts), text=True, timeout=120, check=True,
        )
        return json.loads(run.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return [{'status': 'scan_error', 'error': str(error)} for _ in texts]


def inspect_project_license(root, override, ask):
    override = override.strip() if override else None
    files, pending, texts = [], [], []
    try:
        paths = sorted(root.iterdir())
    except OSError as error:
        return {'status': 'unreadable', 'files': [], 'error': str(error)}
    for path in paths:
        if not LICENSE_NAMES.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        record = {'file': str(path)}
        files.append(record)
        try:
            text = path.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeError) as error:
            record.update(status='unreadable', error=str(error))
            continue
        if text.strip():
            pending.append(record)
            texts.append(text)
        else:
            record['status'] = 'empty'
    if texts:
        for record, evidence in zip(pending, scancode_expressions(texts)):
            record.update(evidence, source='scancode', scanner_profile='spdx_reference_texts')

    answer = {'source': 'user', 'license': override} if override else None
    identified = {record['license'] for record in files if record.get('license')}
    if answer:
        status = 'identified'
    elif len(identified) > 1 or any(record['status'] == 'ambiguous' for record in files):
        status = 'ambiguous'
    elif len(identified) == 1 and all(record.get('license') for record in files):
        status = 'identified'
    else:
        status = 'unresolved' if files else 'missing'
        answer = supplied_license(ask, {'kind': 'project', 'id': str(root)})
        if answer and answer.get('license'):
            status = 'identified'
    result = {'status': status, 'files': files}
    if answer:
        result['user_evidence'] = answer
    if status == 'identified':
        result['license'] = answer['license'] if answer else next(iter(identified))
    return result
