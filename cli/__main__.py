"""Scan a Python project directory and write a JSON license report."""
import argparse
import json
from pathlib import Path
import sys

from .licenses import DEFAULT_DB, inspect_file, inspect_project
from .models import MODEL_ENGINES, validate_model_engine
from .report import build_report


def ask_license(target):
    if target['kind'] == 'package':
        label = ', '.join(target['candidates'])
        label = f"import {target['import']} ({label})"
    elif target['kind'] == 'project':
        label = f"项目 {target['id']}"
    else:
        label = f"{target['kind']} {target['id']}"
        if target['revision']:
            label += f"@{target['revision']}"
    print(f'{label} 的许可证未查到，请输入许可证标识或来源链接，回车跳过。',
          file=sys.stderr, flush=True)
    return sys.stdin.readline().strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='Project directory or individual Python file')
    parser.add_argument('--root', help='Project root')
    parser.add_argument('--db', default=DEFAULT_DB, help='SQLite license database')
    parser.add_argument('-o', '--output', type=Path, metavar='FILE',
                        help='Save the JSON report to a UTF-8 file')
    parser.add_argument('--models', action='store_true', help='Check Hugging Face model lineage')
    parser.add_argument('--model-engine', choices=MODEL_ENGINES,
                        help='Model argument inference (default: astroid when installed, otherwise basic)')
    parser.add_argument('--flag-license', action='append', default=[], metavar='LICENSE',
                        help='Flag a model or dataset license label (repeatable)')
    parser.add_argument('--project-license', metavar='LICENSE',
                        help='Override the project license for direct dependency and model checks')
    parser.add_argument('--ask-license', action='store_true',
                        help='Request a label or source URL for missing license evidence')
    args = parser.parse_args()
    if args.flag_license and not args.models:
        parser.error('--flag-license requires --models')
    if args.model_engine and not args.models:
        parser.error('--model-engine requires --models')
    try:
        validate_model_engine(args.model_engine)
    except ValueError as error:
        parser.error(str(error))
    inspect = inspect_project if args.source.is_dir() else inspect_file
    report = inspect(args.source, db_path=args.db, root=args.root, check_models=args.models,
                     model_engine=args.model_engine,
                     flag_model_licenses=args.flag_license, project_license=args.project_license,
                     license_fallback=ask_license if args.ask_license else None)
    output = json.dumps(build_report(report), ensure_ascii=False, indent=2) + '\n'
    if args.output is not None:
        try:
            args.output.write_text(output, encoding='utf-8')
        except OSError as error:
            parser.exit(1, f'Cannot write report to {args.output}: {error}\n')
    else:
        print(output, end='')


if __name__ == '__main__':
    main()
