"""Statically inspect a Python file and look up third-party licenses in SQLite."""
import ast
from contextlib import closing
from importlib import metadata
import os
from pathlib import Path
import pkgutil
import re
import sqlite3
import sys
import sysconfig
import tokenize

from .evidence import supplied_license
from .models import hub_metadata, inspect_models, model_loads
from .project_evidence import (
    inspect_dependency_version, inspect_project_license, normalize, requirements_pins,
)
from .silence import compare_package


DEFAULT_DB = Path(__file__).resolve().parents[1] / 'data' / 'bq.sqlite'
ALIASES = {
    'PIL': ['Pillow'],
    'cv2': ['opencv-python', 'opencv-contrib-python', 'opencv-python-headless',
            'opencv-contrib-python-headless'],
    'sklearn': ['scikit-learn'],
    'yaml': ['PyYAML'],
    'bs4': ['beautifulsoup4'],
    'Crypto': ['pycryptodome', 'pycrypto'],
    'dateutil': ['python-dateutil'],
    'dotenv': ['python-dotenv'],
    'OpenSSL': ['pyOpenSSL'],
}


def indexed_package_names(db, normalized):
    """Narrow the lookup with the existing name index before normalizing."""
    prefix, separator, _ = normalized.partition('-')
    if 'k' in prefix:
        # SQLite NOCASE is ASCII-only. Python also lowercases K to k.
        head = prefix.split('k', 1)[0]
        patterns = [head + 'k%', head + 'K%']
    elif separator:
        patterns = [prefix + suffix for suffix in ('-%', '.%', r'\_%')]
    else:
        return {name for (name,) in db.execute(
            'SELECT DISTINCT name FROM packages WHERE name COLLATE NOCASE = ?', (normalized,)
        ) if normalize(name) == normalized}
    return {
        name for pattern in patterns
        for (name,) in db.execute(
            r"SELECT DISTINCT name FROM packages WHERE name LIKE ? ESCAPE '\'", (pattern,)
        )
        if normalize(name) == normalized
    }


def project_root(source):
    for parent in source.parents:
        # A worktree has a .git file. An empty .git directory is not a repository.
        if any((parent / marker).is_file() for marker in
               ('pyproject.toml', 'setup.py', 'setup.cfg', '.git', '.git/HEAD')):
            return parent
    parent = source.parent
    while (parent / '__init__.py').is_file():
        parent = parent.parent
    return parent


def stdlib_names():
    if hasattr(sys, 'stdlib_module_names'):
        return sys.stdlib_module_names
    # Python 3.8/3.9: list only stdlib roots, excluding site-packages.
    paths = {sysconfig.get_path('stdlib'), sysconfig.get_path('platstdlib')}
    paths |= {str(Path(path) / 'lib-dynload') for path in paths if path}
    return set(sys.builtin_module_names) | {
        module.name for module in pkgutil.iter_modules([p for p in paths if p])
    }


def installed_mapping():
    if hasattr(metadata, 'packages_distributions'):
        return metadata.packages_distributions()
    result = {}
    for distribution in metadata.distributions():
        name = distribution.metadata.get('Name')
        if name:
            for module in (distribution.read_text('top_level.txt') or '').split():
                result.setdefault(module, []).append(name)
    return result


def parse_source(source):
    with tokenize.open(str(source)) as stream:
        return ast.parse(stream.read(), filename=str(source))


def collect_imports(source, root, *, tree=None, standard=None):
    tree = parse_source(source) if tree is None else tree
    roots = {root, root / 'src', source.parent}
    # Support imports within traditional nested package layouts.
    parent = source.parent
    while (parent / '__init__.py').is_file():
        roots.add(parent)
        parent = parent.parent
        roots.add(parent)
    standard = stdlib_names() if standard is None else standard
    external, excluded = {}, []
    for node in sorted(ast.walk(tree), key=lambda item: getattr(item, 'lineno', 0)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                excluded.append({'import': '.' * node.level + (node.module or ''),
                                 'line': node.lineno, 'reason': 'relative'})
                continue
            modules = [node.module] if node.module else []
        else:
            continue
        for module in modules:
            top = module.split('.')[0]
            occurrence = {'import': module, 'line': node.lineno}
            # Built-in modules cannot be shadowed by project files.
            if top in sys.builtin_module_names:
                reason = 'stdlib'
            elif any((base / (top + '.py')).is_file() or (base / top).is_dir()
                     for base in roots):
                reason = 'project'
            elif top in standard:
                reason = 'stdlib'
            else:
                reason = None
            if reason:
                excluded.append(dict(occurrence, reason=reason))
            else:
                external.setdefault(top, []).append(occurrence)
    return external, excluded


def inspect_file(source, db_path=DEFAULT_DB, root=None, overrides=None, mapping=None, *,
                 check_models=False, flag_model_licenses=(), license_fallback=None,
                 fetch_metadata=None, project_license=None):
    """Return import/license analysis for one Python file as a dictionary.

    ``root`` identifies project modules; omitted roots are inferred from project
    markers or package boundaries. ``overrides`` maps import names to distribution
    names. ``mapping`` optionally supplies import-to-distribution lists, replacing
    installed-environment discovery. Filesystem, syntax and SQLite errors propagate
    to the caller. The source is never executed and the database is read-only.

    ``check_models`` checks Hugging Face model references and their disclosed
    lineage. When installed, Astroid infers unresolved arguments, including
    constants from sibling modules. Candidate IDs or revisions are retained
    for review and do not trigger metadata queries.
    ``flag_model_licenses`` flags matching model or dataset license
    labels for review. ``license_fallback(target)`` can return a license label
    or source URL for missing evidence. ``fetch_metadata(kind, id, revision)``
    can supply Hub API response objects from an alternative provider.
    Each import's ``compatibility`` compares its resolved release to the project
    using SILENCE. Model checks use separate term-based rules.
    ``project_license`` overrides the automatically identified project license.
    """
    source = Path(source).resolve(strict=True)
    root = resolve_root(source, root, project_root(source) if root is None else None)
    return inspect_sources(source, root, (source,), db_path, overrides, mapping, check_models,
                           flag_model_licenses, license_fallback, fetch_metadata, project_license)


def resolve_root(source, root, default):
    root = Path(root).resolve(strict=True) if root is not None else default
    if not root.is_dir():
        raise ValueError('Project root must be a directory')
    try:
        source.relative_to(root)
    except ValueError:
        raise ValueError('Source must be inside the project root') from None
    return root


def python_files(directory, on_error):
    excluded = {'.git', '.hg', '.svn', '__pycache__', '.tox', '.nox', '.venv'}
    for base, directories, filenames in os.walk(directory, onerror=on_error):
        parent = Path(base)
        directories[:] = sorted(
            name for name in directories
            if name not in excluded and not (parent / name / 'pyvenv.cfg').is_file()
        )
        for name in sorted(filenames):
            path = parent / name
            if path.suffix == '.py' and not path.is_symlink() and path.is_file():
                yield path


def inspect_project(source, db_path=DEFAULT_DB, root=None, overrides=None, mapping=None, *,
                    check_models=False, flag_model_licenses=(), license_fallback=None,
                    fetch_metadata=None, project_license=None):
    """Scan Python sources under a directory and share lookups across files.

    The options are the same as for ``inspect_file``. Individual traversal and
    parsing errors are reported alongside results from readable sources.
    """
    source = Path(source).resolve(strict=True)
    if not source.is_dir():
        raise NotADirectoryError(str(source))
    root = resolve_root(source, root, source)
    errors = []
    paths = python_files(source, lambda error: errors.append(source_error(error.filename, error)))
    # The CLI supplies source, root, db_path, and check_models from the source
    # argument, --root, --db, and --models. It maps --flag-license to
    # flag_model_licenses and --project-license to project_license.
    # --ask-license enables license_fallback.
    # This function prepares paths and errors. Python callers can also supply
    # overrides, mapping, and fetch_metadata.
    return inspect_sources(source, root, paths, db_path, overrides, mapping, check_models,
                           flag_model_licenses, license_fallback, fetch_metadata, project_license,
                           errors=errors)


def source_error(path, error):
    item = {'file': str(path), 'error': type(error).__name__, 'message': str(error)}
    if isinstance(error, SyntaxError) and error.lineno is not None:
        item['line'] = error.lineno
    return item


def inspect_sources(source, root, paths, db_path, overrides, mapping, check_models,
                    flag_model_licenses, license_fallback, fetch_metadata, project_license,
                    *, errors=None):
    external, excluded, loads, files = {}, [], [], []
    standard = stdlib_names()
    for path in paths:
        try:
            tree = parse_source(path)
        except (OSError, SyntaxError, UnicodeError) as error:
            if errors is None:
                raise
            errors.append(source_error(path, error))
            continue
        files.append(str(path))
        imports, local = collect_imports(path, root, tree=tree, standard=standard)
        if errors is not None:
            for entry in local:
                entry['file'] = str(path)
            for entries in imports.values():
                for entry in entries:
                    entry['file'] = str(path)
        excluded.extend(local)
        for module, occurrences in imports.items():
            external.setdefault(module, []).extend(occurrences)
        if check_models:
            loads.extend(model_loads(tree, imports, path, root))

    db_path = Path(db_path).resolve(strict=True)
    try:
        pins = requirements_pins(root)
    except (OSError, UnicodeError) as error:
        if errors is None:
            raise
        errors.append(source_error(root / 'requirements.txt', error))
        pins = {}
    results = lookup_imports(source, db_path, external, overrides, mapping, license_fallback, pins)
    report = {'source': str(source), 'project_root': str(root), 'database': str(db_path),
              'imports': results, 'excluded_imports': excluded}
    if errors is not None:
        report.update(files=files, errors=errors)
    report['project_license'] = inspect_project_license(root, project_license, license_fallback)
    for entry in results:
        entry['compatibility'] = compare_package(entry, report['project_license'].get('license'))
    if check_models:
        flagged = {label.strip().casefold() for label in flag_model_licenses if label.strip()}
        report['models'] = inspect_models(loads, flagged, license_fallback,
                                          fetch_metadata or hub_metadata,
                                          report['project_license'].get('license'))
    return report


def lookup_imports(source, db_path, external, overrides, mapping, license_fallback, pins):
    overrides = overrides or {}
    if mapping is None:
        mapping = installed_mapping() if external.keys() - overrides.keys() else {}
    results = []
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        has_declaration = any(row['name'] == 'license_expression'
                              for row in db.execute('PRAGMA table_info(packages)'))
        indexed = any(row['name'] == 'packages_name'
                      for row in db.execute('PRAGMA index_list(packages)'))
        names, all_names, version_evidence = {}, None, {}
        for module, occurrences in sorted(external.items()):
            if module in overrides:
                candidates, resolution = [overrides[module]], 'explicit_mapping'
            elif mapping.get(module):
                candidates, resolution = mapping[module], 'installed_metadata'
            elif module in ALIASES:
                candidates, resolution = ALIASES[module], 'alias_candidates'
            else:
                candidates, resolution = [module], 'same_name_candidate'
            matches, declarations = [], []
            normalized = {normalize(candidate) for candidate in candidates}
            for candidate in normalized - names.keys():
                if all_names is not None:
                    names[candidate] = all_names.get(candidate, set())
                elif indexed and re.fullmatch(r'[a-z0-9-]+', candidate):
                    names[candidate] = indexed_package_names(db, candidate)
                else:
                    all_names = {}
                    for (name,) in db.execute('SELECT DISTINCT name FROM packages'):
                        if name:
                            all_names.setdefault(normalize(name), set()).add(name)
                    names[candidate] = all_names.get(candidate, set())
            actual_names = sorted({name for candidate in normalized for name in names[candidate]})
            # Query actual DB spellings; do not assume import == distribution name.
            for name in {name.casefold(): name for name in actual_names}.values():
                groups = [dict(row) for row in db.execute('''
                    SELECT name, "scancode-license", scan_status,
                           COUNT(DISTINCT version) AS version_count,
                           MIN(upload_time) AS first_upload_time,
                           MAX(upload_time) AS last_upload_time
                    FROM packages WHERE name COLLATE NOCASE = ?
                    GROUP BY name, "scancode-license", scan_status
                    ORDER BY name, "scancode-license", scan_status
                ''', (name,))]
                matches.extend(groups)
                if has_declaration and any(group['scan_status'] == 'missing' for group in groups):
                    declarations.extend(dict(row, source='package_metadata') for row in db.execute('''
                        SELECT name, TRIM(license_expression) AS license,
                               COUNT(DISTINCT version) AS version_count,
                               MIN(upload_time) AS first_upload_time,
                               MAX(upload_time) AS last_upload_time
                        FROM packages WHERE name COLLATE NOCASE = ? AND scan_status = 'missing'
                            AND NULLIF(TRIM(license_expression), '') IS NOT NULL
                        GROUP BY name, TRIM(license_expression)
                        ORDER BY name, license
                    ''', (name,)))
            entry = {'import': module, 'occurrences': occurrences,
                     'candidate_packages': sorted(set(candidates)),
                     'resolution': resolution, 'status': 'found' if matches else 'not_found',
                     'license_results': matches}
            if declarations:
                entry['license_evidence'] = declarations
            for candidate in entry['candidate_packages']:
                key = normalize(candidate)
                if key not in version_evidence:
                    version_evidence[key] = inspect_dependency_version(
                        db, candidate, names[key], pins.get(key), has_declaration,
                    )
            entry['version_evidence'] = [
                dict(version_evidence[normalize(candidate)], package=candidate)
                for candidate in entry['candidate_packages']
            ]
            results.append(entry)

    for entry in results:
        versions = [item for item in entry.get('version_evidence', ()) if 'version' in item]
        if len(versions) == 1:
            evidence = versions[0]
            if evidence['status'] != 'found':
                answer = supplied_license(license_fallback, {
                    'kind': 'package', 'import': entry['import'], 'source': str(source),
                    'candidates': [evidence['package']], 'occurrences': entry['occurrences'],
                    'version': evidence['version'],
                })
                if answer:
                    evidence['user_evidence'] = answer
            continue
        if entry.get('license_evidence') or any(
                row['scan_status'] == 'detected' and row['scancode-license']
                for row in entry['license_results']):
            continue
        answer = supplied_license(license_fallback, {
            'kind': 'package', 'import': entry['import'], 'source': str(source),
            'candidates': entry['candidate_packages'], 'occurrences': entry['occurrences'],
        })
        if answer:
            entry['license_evidence'] = [answer]

    return results

