"""Scan root license files with ScanCode's SPDX reference-text index."""
import json
import sys

from licensedcode import cache
from licensedcode.index import LicenseIndex
from licensedcode.models import (
    build_rules_from_licenses, get_all_spdx_key_tokens, get_license_tokens, load_licenses,
)


def scan(texts):
    licenses = load_licenses()
    references = {
        key: license_obj for key, license_obj in licenses.items()
        if license_obj.spdx_license_key
        and not license_obj.spdx_license_key.startswith('LicenseRef-')
    }
    index = LicenseIndex(
        build_rules_from_licenses(references),
        _spdx_tokens=set(get_all_spdx_key_tokens(licenses)),
        _license_tokens=set(get_license_tokens()),
    )
    symbols = cache.build_spdx_symbols(licenses)
    licensing = cache.build_licensing(licenses)
    # ScanCode's SPDX parser and renderer use its shared cache. Set it in the
    # scanner subprocess so they do not load the full rule index on first use.
    cache._LICENSE_CACHE = cache.LicenseCache(
        db=licenses, index=index, licensing=licensing, spdx_symbols=symbols,
        unknown_spdx_symbol=cache.build_unknown_spdx_symbol(licenses),
    )
    results = []
    for text in texts:
        matches = []
        for match in index.match(query_string=text, expression_symbols=symbols, min_score=95):
            expression = str(cache.build_spdx_license_expression(
                match.rule.license_expression, licensing=licensing,
            ))
            matches.append({
                'license': expression, 'rule': match.rule.identifier,
                'start_line': match.start_line, 'end_line': match.end_line,
                'score': match.score(), 'coverage': match.coverage(),
            })
        labels = sorted({match['license'] for match in matches
                         if 'LicenseRef-scancode-unknown' not in match['license']})
        result = {'status': 'unrecognized', 'matches': matches}
        if len(labels) == 1:
            result.update(status='identified', license=labels[0])
        elif labels:
            result.update(status='ambiguous', licenses=labels)
        results.append(result)
    return results


if __name__ == '__main__':
    json.dump(scan(json.load(sys.stdin)), sys.stdout)
