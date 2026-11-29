"""Validate YAML flowcharts and control pipeline runs one event at a time."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

try:
    import pipeline_runtime as runtime
except ValueError as exc:
    sys.exit(f'pipeline: {exc}')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)

    validate = commands.add_parser('validate', help='validate and print the YAML graph')
    validate.add_argument('definition', type=Path)
    validate.set_defaults(handler=runtime.validate)

    start = commands.add_parser('start', help='create a private run with a snapshot of the YAML')
    start.add_argument('--scope', choices=sorted(runtime.SCOPE_MODES),
                       help='limit the run to the whole repository or listed files')
    start.add_argument('--file', action='append', dest='files', default=[], metavar='PATH',
                       help='relative file in a files-scoped run; repeatable')
    start.set_defaults(handler=runtime.start)

    status = commands.add_parser('status', help='show the current node and available events')
    status.add_argument('--history', action='store_true')
    status.add_argument('--graph', action='store_true')
    status.set_defaults(handler=runtime.status)

    advance = commands.add_parser('advance', help='record an event and follow one transition')
    advance.add_argument('--expect', type=int, required=True, metavar='REVISION', dest='expected_revision')
    advance.add_argument('--event', required=True)
    advance.add_argument('--evidence', required=True)
    advance.set_defaults(handler=runtime.advance)

    report = commands.add_parser('report', help='record progress without following a transition')
    report.add_argument('--kind', required=True)
    report.add_argument('--task', dest='task_id', metavar='ID')
    report.add_argument('--label')
    report.add_argument('--message')
    report.add_argument('--percent', type=int)
    report.add_argument('--outcome', choices=('ok', 'failed', 'skipped'))
    report.add_argument('--reason')
    report.set_defaults(handler=runtime.report)

    for command in (start, status, advance, report):
        command.add_argument('name', metavar='NAME')
        command.add_argument('run_id', metavar='RUN_ID')
    for command in (start, advance, report):
        command.add_argument('--session', dest='session_id', metavar='ID', help='bind an owner session')

    list_runs = commands.add_parser('list', help='list runs by most recent activity')
    list_runs.add_argument('--pipeline', metavar='NAME')
    list_runs.add_argument('--status', choices=sorted(runtime.STATUSES))
    list_runs.set_defaults(handler=runtime.list_runs)

    legacy = commands.add_parser('import-legacy', help='import v2 state.json files without modifying them')
    legacy.add_argument('--dry-run', action='store_true')
    legacy.set_defaults(handler=runtime.import_legacy)

    arguments = vars(parser.parse_args())
    handler = arguments.pop('handler')
    command = arguments.pop('command')
    try:
        result = handler(**arguments)
    except (OSError, ValueError, sqlite3.Error, *runtime.YAML_ERRORS) as exc:
        print(f'pipeline: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if command == 'import-legacy' and result['failed']:
        print('pipeline: one or more legacy runs could not be imported', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
