"""Command line entry point for operators and local development."""

import argparse
import json
import os
from pathlib import Path
import sys

from pydantic import ValidationError

from .azure import DevOps
from .planning import RunRequest
from .runs import Runs
from .terraform import extract


def main():
    parser = argparse.ArgumentParser(prog='python -m infraops')
    commands = parser.add_subparsers(dest='command', required=True)
    serve = commands.add_parser('serve', help='Open the local monitoring dashboard')
    serve.add_argument('--port', type=int, default=8000)
    run = commands.add_parser('run', help='Validate and run a JSON workflow request')
    run.add_argument('request', type=Path)
    read = commands.add_parser('extract', help='Print Terraform module interfaces')
    read.add_argument('module')
    show = commands.add_parser('show', help='Print a saved run')
    show.add_argument('run_id')
    queue = commands.add_parser('queue', help='Queue an explicitly authorized Azure DevOps pipeline')
    queue.add_argument('run_id')
    queue.add_argument('--branch', required=True)
    queue.add_argument('--approve-queue', action='store_true', help='Confirm authorization for the configured pipeline and branch')
    reconcile = commands.add_parser('reconcile', help='Link a verified build after an unconfirmed queue request')
    reconcile.add_argument('run_id')
    reconcile.add_argument('build_id', type=int)
    args = parser.parse_args()

    try:
        if args.command == 'serve':
            import uvicorn
            from .api import create_app

            uvicorn.run(create_app(), host='127.0.0.1', port=args.port, proxy_headers=False)
            return 0
        if args.command == 'extract':
            result = extract(Path(os.getenv('INFRA_ROOT', '.')), args.module)
        elif args.command == 'run':
            request = RunRequest.model_validate_json(args.request.read_text(encoding='utf-8-sig'))
            runs = Runs.from_env()
            result = runs.execute(runs.create(request)['id'])
        elif args.command == 'show':
            result = Runs.from_env().get(args.run_id)
        elif args.command == 'reconcile':
            result = Runs.from_env().reconcile(args.run_id, args.build_id, DevOps.from_env())
        else:
            if not args.approve_queue:
                raise ValueError('Queueing an Azure DevOps pipeline requires --approve-queue')
            if os.getenv('INFRA_ENABLE_LIVE') != '1':
                raise ValueError('Set INFRA_ENABLE_LIVE=1 to queue pipelines')
            result = Runs.from_env().queue(args.run_id, args.branch, args.approve_queue, DevOps.from_env())
    except (ValueError, OSError, KeyError, ValidationError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return int(args.command == 'run' and result['status'] != 'succeeded')


if __name__ == '__main__':
    sys.exit(main())
