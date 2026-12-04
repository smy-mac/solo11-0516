"""Command-line interface for the local SQLite ledger."""
import argparse
import json
import sqlite3
from pathlib import Path

from .audit import audit, show
from .demo import SCENARIOS, demo
from .operations import GROUPS, QUERIES, query, submit
from .store import Book, Reject, dump, number, require


def query_args(parser):
    parser.add_argument('--kind')
    parser.add_argument('--id', dest='identity')
    parser.add_argument('--at', type=int)
    parser.add_argument('--start', type=int)
    parser.add_argument('--end', type=int)
    parser.add_argument('--concentration', help='整数或 {"n":分子,"d":分母}')


def parser():
    root = argparse.ArgumentParser(description='合成训练水厂离线账簿')
    root.add_argument('--db', type=Path, help='SQLite 文件路径')
    commands = root.add_subparsers(dest='group', required=True)
    commands.add_parser('init', help='建立或重开账簿')
    commands.add_parser('audit', help='核对守恒和实作回执')
    query_args(commands.add_parser('show', help='查询状态、投影和历史'))
    commands.add_parser('demo', help='运行离线合成场景').add_argument('--scenario', choices=SCENARIOS, required=True)
    for group, handlers in GROUPS.items():
        child = commands.add_parser(group, help=f'{group} 业务组')
        operations = child.add_subparsers(dest='operation', required=True)
        query_args(operations.add_parser('show', help='查询本组状态'))
        for operation in list(handlers) + [name for name in QUERIES.get(group, {}) if name not in handlers]:
            operations.add_parser(operation, help=f'{group} {operation}').add_argument('--file', type=Path, required=True)
    return root


TABLES = {
    'filter': 'filter_cell filter_run wash_event wash_cycle washwater_basin wash_source disposal',
    'contact': 'contact_lane water_parcel chemical_batch dose_event contact_interval path_attempt assessment',
    'reservoir': 'reservoir_cell water_inventory port mix_transfer blend_execution draw_event admission',
}


def main(argv=None):
    root = parser()
    args = root.parse_args(argv)
    if args.db is None:
        root.error('需要 --db')
    operation = getattr(args, 'operation', args.group)
    try:
        if args.group != 'init':
            require(args.db.is_file(), 'database_missing')
        with Book(args.db) as book:
            if args.group == 'init':
                book.init()
                result = dict(status='success', schema_version=1)
            elif operation in ('audit', 'show'):
                book.db.execute('BEGIN')
                if operation == 'audit':
                    result = audit(book)
                else:
                    params = {name: getattr(args, name) for name in ('kind', 'identity', 'at', 'start', 'end')}
                    for name in ('at', 'start', 'end'):
                        if params[name] is not None:
                            number(params[name], integer=True)
                    if args.concentration is not None:
                        params['concentration'] = number(json.loads(args.concentration))
                    result = show(book, **params)
                    if args.group in GROUPS:
                        result['objects'] = [row for row in result['objects'] if row['kind'] in TABLES[args.group].split()]
                        result['receipts'] = [r for r in result['receipts'] if r['group'] == args.group]
                book.db.rollback()
            elif operation == 'demo':
                result = demo(book, args.scenario)
            elif operation in QUERIES.get(args.group, {}):
                book.db.execute('BEGIN')
                try:
                    result = query(book, args.group, operation, json.loads(args.file.read_text(encoding='utf-8')))
                finally:
                    book.db.rollback()
            else:
                result = submit(book, args.group, operation, json.loads(args.file.read_text(encoding='utf-8')))
        print(dump(result))
        return 2 if result.get('status') == 'rejected' or result.get('ok') is False else 0
    except Reject as error:
        print(dump(dict(status='rejected', reason=error.reason, **error.details)))
        return 2
    except (OSError, sqlite3.Error, ValueError) as error:
        print(dump(dict(status='error', reason='input_or_storage', detail=str(error))))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
