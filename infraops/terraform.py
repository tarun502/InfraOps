"""Read Terraform interfaces without evaluating expressions or collecting values."""

import json
from pathlib import Path

import hcl2
from lark.exceptions import UnexpectedInput


def blocks(document, kind):
    value = document.get(kind, [])
    return value if isinstance(value, list) else [value]


def read_module(directory: Path) -> dict:
    files = sorted(path for path in directory.iterdir()
                   if path.name.endswith(('.tf', '.tf.json')) and not path.name.startswith(('.', '#')))
    if not files:
        raise ValueError(f'No Terraform files in {directory.name}')
    result = {kind: {} for kind in ('variables', 'outputs', 'resources', 'data', 'calls')}
    for path in files:
        if path.resolve().parent != directory:
            raise ValueError(f'Terraform file escapes its module: {path.name}')
        try:
            with path.open(encoding='utf-8-sig') as source:
                document = json.load(source) if path.name.endswith('.json') else hcl2.load(source)
            for kind, target in [('variable', 'variables'), ('output', 'outputs'),
                                 ('resource', 'resources'), ('data', 'data'), ('module', 'calls')]:
                for block in blocks(document, kind):
                    for name, fields in block.items():
                        if kind in ('resource', 'data'):
                            entries = {f'{name}.{key}': {'type': name} for key in fields}
                        elif kind == 'variable':
                            entries = {name: {'required': 'default' not in fields,
                                              'type': fields.get('type', 'any'),
                                              'sensitive': fields.get('sensitive') is True}}
                        elif kind == 'module':
                            entries = {name: {'source': fields.get('source'),
                                              'inputs': sorted(set(fields) - {'source', 'version', 'providers', 'count', 'for_each', 'depends_on'})}}
                        else:
                            entries = {name: {'sensitive': fields.get('sensitive') is True,
                                              'has_value': 'value' in fields}}
                        if result[target].keys() & entries.keys():
                            raise ValueError(f'duplicate {kind} declaration for {name}')
                        result[target].update(entries)
        except (ValueError, TypeError, AttributeError, IndexError, UnexpectedInput) as exc:
            raise ValueError(f'{path.name}: invalid Terraform configuration ({type(exc).__name__})') from exc
    return result


def extract(root: Path, relative: str) -> list[dict]:
    root = root.resolve()
    inventory = {}
    active = set()

    def visit(directory):
        if not directory.is_relative_to(root):
            raise ValueError('Terraform module path escapes the configured workspace')
        identifier = directory.relative_to(root).as_posix()
        if identifier in active:
            raise ValueError(f'Cyclic module reference at {identifier}')
        if identifier in inventory:
            return identifier
        active.add(identifier)
        module = read_module(directory)
        inventory[identifier] = {'path': identifier, **module}
        for call in module['calls'].values():
            source = call['source']
            if not isinstance(source, str) or not source or '${' in source:
                raise ValueError(f'Module source in {identifier} must be a literal string')
            if source.startswith(('./', '../')):
                call['local_module'] = visit((directory / source).resolve())
            elif Path(source).is_absolute() or '\\' in source:
                raise ValueError(f'Unsupported module source path in {identifier}')
            else:
                # Remote sources may embed credentials. Keep them out of persisted metadata.
                call['source'] = None
        active.remove(identifier)
        return identifier

    visit((root / relative).resolve())
    return list(inventory.values())


def static_diagnostics(inventory: list[dict]) -> list[dict]:
    modules = {module['path']: module for module in inventory}
    diagnostics = []
    for module in inventory:
        for name, output in module['outputs'].items():
            if not output['has_value']:
                diagnostics.append({'severity': 'error', 'summary': f"{module['path']}: output {name} requires value"})
        for name, call in module['calls'].items():
            child = modules.get(call.get('local_module'))
            if child is None:
                diagnostics.append({'severity': 'warning', 'summary': f"{module['path']}: {name} uses a remote module"})
                continue
            supplied = set(call['inputs'])
            required = {key for key, value in child['variables'].items() if value['required']}
            for key in sorted(required - supplied):
                diagnostics.append({'severity': 'error', 'summary': f"{module['path']}: {name} requires {key}"})
            for key in sorted(supplied - child['variables'].keys()):
                diagnostics.append({'severity': 'error', 'summary': f"{module['path']}: {name} has no input {key}"})
    return diagnostics
