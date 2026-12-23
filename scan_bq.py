"""Stream BigQuery JSONL into SQLite and scan each distinct license with ScanCode."""
import argparse
from contextlib import closing
import gc
import hashlib
import importlib.metadata
import json
import multiprocessing
from pathlib import Path
import sqlite3
import time

from cli.package_names import build_package_names, has_package_names


ROOT = Path(__file__).resolve().parent


def scan_license(text):
    # Package metadata can contain short identifiers (e.g. MIT) as well as text.
    from packagedcode.licensing import get_license_detections_and_expression
    from packagedcode.licensing import get_declared_license_expression_spdx

    detections, expression = get_license_detections_and_expression(text)
    spdx = get_declared_license_expression_spdx(expression)
    return {
        'detected_license_expression': expression,
        'detected_license_expression_spdx': spdx,
        'license_detections': detections,
    }


def scan_one(text):
    try:
        return text, scan_license(text), None
    except Exception as exc:
        return text, None, str(exc)


def iter_scans(db, workers):
    pool = None
    try:
        if workers > 1:
            # Load once before forking so workers share the large rule index.
            scan_license('MIT')
            gc.collect()
            gc.freeze()
            pool = multiprocessing.get_context('fork').Pool(workers)
        pending = db.execute("SELECT license FROM license_scans WHERE status != 'done'")
        while True:
            batch = pending.fetchmany(128)
            if not batch:
                break
            texts = [row[0] for row in batch]
            results = pool.imap_unordered(scan_one, texts) if pool else map(scan_one, texts)
            yield from results
    finally:
        if pool:
            pool.terminate()
            pool.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path)
    parser.add_argument('--db', type=Path, default=ROOT / 'data/bq.sqlite')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--import-only', action='store_true')
    mode.add_argument('--rebuild-package-names', action='store_true',
                      help='Refresh the normalized name index from an existing --db without the JSONL input')
    parser.add_argument('--workers', type=int, default=1, help='Linux fork workers sharing the ScanCode index')
    args = parser.parse_args()
    if args.rebuild_package_names:
        uri = args.db.resolve(strict=True).as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            build_package_names(db)
        return
    if args.workers < 1:
        parser.error('--workers must be positive')
    sources = sorted((ROOT / 'data').glob('bq*.json'))
    source = args.input or (sources[0] if len(sources) == 1 else None)
    if source is None:
        parser.error('Specify --input when there is not exactly one data/bq*.json')
    digest = hashlib.sha256()
    with source.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    source_hash = digest.hexdigest()
    db = sqlite3.connect(args.db)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS license_scans (
            license TEXT PRIMARY KEY,
            "scancode-license" TEXT,
            scan_result TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            error TEXT
        );
        CREATE TABLE IF NOT EXISTS packages (
            id INTEGER PRIMARY KEY,
            name TEXT,
            version TEXT,
            upload_time TEXT,
            license TEXT,
            license_expression TEXT,
            "scancode-license" TEXT,
            scan_status TEXT NOT NULL,
            raw_json TEXT NOT NULL
        );
    ''')
    previous = db.execute("SELECT value FROM metadata WHERE key='source_sha256'").fetchone()
    if previous and previous[0] != source_hash:
        raise SystemExit('Database belongs to different input; use a new --db path.')
    complete = db.execute("SELECT value FROM metadata WHERE key='import_complete'").fetchone()
    if not complete:
        with db:
            db.execute('DELETE FROM packages')
            db.execute('DELETE FROM license_scans')
            db.execute('INSERT OR REPLACE INTO metadata VALUES (?, ?)', ('source_sha256', source_hash))
            db.execute('INSERT OR REPLACE INTO metadata VALUES (?, ?)', ('source_path', str(source.resolve())))
            with source.open(encoding='utf-8') as stream:
                for number, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        license_text = row.get('license')
                        if license_text is not None and not isinstance(license_text, str):
                            raise ValueError('license must be a string or null')
                    except (ValueError, AttributeError) as exc:
                        raise ValueError(f'Invalid input at line {number}: {exc}') from exc
                    present = bool(license_text and license_text.strip())
                    db.execute('INSERT INTO packages VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)',
                               (number, row.get('name'), row.get('version'), row.get('upload_time'),
                                license_text, row.get('license_expression'),
                                'pending' if present else 'missing', line.rstrip('\r\n')))
                    if present:
                        db.execute('INSERT OR IGNORE INTO license_scans (license) VALUES (?)', (license_text,))
                    if number % 100000 == 0:
                        print(f'Imported {number:,} rows', flush=True)
            db.execute('CREATE INDEX IF NOT EXISTS packages_license ON packages(license)')
            db.execute('CREATE INDEX IF NOT EXISTS packages_name ON packages(name COLLATE NOCASE)')
            build_package_names(db)
            db.execute('INSERT OR REPLACE INTO metadata VALUES (?, ?)', ('import_complete', 'true'))
    elif not has_package_names(db):
        with db:
            db.execute('BEGIN IMMEDIATE')
            build_package_names(db)
    print('Package counts:', db.execute('SELECT scan_status, COUNT(*) FROM packages GROUP BY scan_status').fetchall(), flush=True)
    if args.import_only:
        db.close()
        return

    version = importlib.metadata.version('scancode-toolkit')
    prior_version = db.execute("SELECT value FROM metadata WHERE key='scancode_version'").fetchone()
    if prior_version and prior_version[0] != version:
        raise SystemExit('ScanCode version changed; use a new database to avoid mixed scan versions.')
    with db:
        db.execute('INSERT OR REPLACE INTO metadata VALUES (?, ?)', ('scancode_version', version))
        db.execute('INSERT OR REPLACE INTO metadata VALUES (?, ?)',
                   ('scanner_api', 'packagedcode.licensing.get_license_detections_and_expression'))
    total = db.execute("SELECT COUNT(*) FROM license_scans WHERE status != 'done'").fetchone()[0]
    print(f'ScanCode {version}: {total:,} distinct licenses to scan', flush=True)
    started = time.monotonic()
    for count, (license_text, result, error) in enumerate(iter_scans(db, args.workers), 1):
        try:
            if error:
                raise RuntimeError(error)
            expression = result.get('detected_license_expression_spdx') or result.get('detected_license_expression')
            with db:
                db.execute('UPDATE license_scans SET "scancode-license"=?, scan_result=?, status=\'done\', error=NULL WHERE license=?',
                           (expression, json.dumps(result, ensure_ascii=False), license_text))
        except Exception as exc:
            with db:
                db.execute("UPDATE license_scans SET status='error', error=? WHERE license=?", (str(exc), license_text))
            print(f'Scan error {count}: {exc}', flush=True)
        if count % 100 == 0 or count == total:
            print(f'Scanned {count:,}/{total:,} distinct licenses ({time.monotonic() - started:.1f}s)', flush=True)
    errors = db.execute("SELECT COUNT(*) FROM license_scans WHERE status != 'done'").fetchone()[0]
    print('Writing cached results back to packages...', flush=True)
    with db:
        db.execute('''
            UPDATE packages
            SET "scancode-license" = (
                SELECT "scancode-license" FROM license_scans s WHERE s.license = packages.license
            ), scan_status = (
                SELECT CASE
                    WHEN s.status = 'error' THEN 'error'
                    WHEN s.status != 'done' THEN 'pending'
                    WHEN s."scancode-license" IS NULL OR s."scancode-license" = 'LicenseRef-scancode-unknown'
                        THEN 'unrecognized'
                    ELSE 'detected' END
                FROM license_scans s WHERE s.license = packages.license
            )
            WHERE scan_status != 'missing'
        ''')
    print('Final package counts:', db.execute('SELECT scan_status, COUNT(*) FROM packages GROUP BY scan_status').fetchall(), flush=True)
    db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    db.close()
    if errors:
        raise SystemExit(f'{errors} scans failed; rerun to retry.')


if __name__ == '__main__':
    main()
