"""Compare license terms between adjacent AI assets."""
import csv
from functools import lru_cache
import json
from pathlib import Path


DATA = Path(__file__).resolve().parent / 'license_rule_data'
ATTITUDES = ('unspecified', 'can', 'cannot', 'must')
# Default attitudes follow the term column order in the CSV files.
DEFAULTS = (2, 2, 2, 2, 1, 1, 2, 2, 2, 1, 1, 2, 1, 1, 1, 2, 1, 2, 1, 1, 1, 2, 1)
UNKNOWN = {'', 'other', 'unknown', 'noassertion', 'none'}


@lru_cache(maxsize=1)
def profiles():
    terms = None
    rows = {}
    for filename in ('ai_license_terms.csv', 'oss_license_terms.csv'):
        with (DATA / filename).open(encoding='utf-8', newline='') as stream:
            header, *records = csv.reader(stream)
        if len(header[1:]) != len(DEFAULTS) or terms not in (None, header[1:]):
            raise ValueError(f'Unexpected license profile columns in {filename}')
        terms = header[1:]
        for name, *values in records:
            rows[Path(name).stem.casefold()] = tuple(int(float(value)) for value in values)
    with (DATA / 'license_aliases.json').open(encoding='utf-8') as stream:
        aliases = json.load(stream)
    # AI rows use their license IDs as file names, including IDs outside
    # the license name map.
    by_license = {label: row for label, row in rows.items() if not label.isdecimal()}
    by_license.update({label: rows[key] for label, key in aliases.items() if key})
    return terms, by_license


def asset_license(evidence):
    labels = {}
    for record in evidence:
        label = record.get('license', '').strip()
        key = label.casefold()
        if key not in UNKNOWN or key == 'other' and record.get('license_link'):
            labels.setdefault(key, label)
    if len(labels) != 1:
        return {'status': 'ambiguous' if labels else 'missing', 'labels': sorted(labels.values())}
    return {'status': 'identified', 'labels': list(labels.values())}


@lru_cache(maxsize=256)
def compare_terms(downstream, upstream):
    terms, labels = profiles()
    conflicts = []
    for term, down, up, default in zip(terms, labels[downstream], labels[upstream], DEFAULTS):
        down_value, up_value = down or default, up or default
        if up_value != 1 and down_value != up_value:
            conflicts.append((term, ATTITUDES[down_value], ATTITUDES[up_value], not down, not up))
    return tuple(conflicts)


def compare_licenses(downstream, upstream):
    """Evaluate the downstream declaration against requirements of its upstream."""
    _, labels = profiles()
    sides = {'downstream': asset_license(downstream), 'upstream': asset_license(upstream)}
    for side in sides.values():
        if side['status'] == 'identified' and side['labels'][0].casefold() not in labels:
            side['status'] = 'unsupported'
    if any(side['status'] != 'identified' for side in sides.values()):
        return dict(sides, status='not_evaluated', conflicts=[])

    conflicts = [
        {'term': term, 'downstream': down, 'upstream': up,
         'downstream_is_default': down_default, 'upstream_is_default': up_default}
        for term, down, up, down_default, up_default in compare_terms(
            sides['downstream']['labels'][0].casefold(),
            sides['upstream']['labels'][0].casefold(),
        )
    ]
    return dict(sides, status='conflict' if conflicts else 'compatible', conflicts=conflicts)
