"""Terraform validation uses a fixed, non-provisioning command sequence."""

import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .terraform import static_diagnostics


def validate(directory: Path, inventory: list[dict], engine: str, executable: str = 'terraform') -> dict:
    diagnostics = static_diagnostics(inventory)
    checks = [{'name': 'Module interface', 'passed': not any(d['severity'] == 'error' for d in diagnostics)}]
    if engine == 'terraform' and checks[0]['passed']:
        binary = shutil.which(executable)
        if binary is None:
            raise ValueError('Terraform executable is unavailable. Set INFRA_TERRAFORM or add Terraform to PATH.')
        with TemporaryDirectory(prefix='infraops-tf-') as data:
            env = {key: value for key, value in os.environ.items() if not key.upper().startswith('TF_CLI_ARGS')}
            env.update(TF_DATA_DIR=data, TF_IN_AUTOMATION='1', TF_INPUT='0', CHECKPOINT_DISABLE='1')

            def command(*args):
                return subprocess.run([binary, *args], cwd=directory, env=env, capture_output=True,
                                      encoding='utf-8', errors='replace', timeout=180, check=False)

            initialized = command('init', '-backend=false', '-input=false', '-lockfile=readonly', '-no-color')
            checks.append({'name': 'Terraform init', 'passed': initialized.returncode == 0})
            if initialized.returncode:
                diagnostics.append({'severity': 'error', 'summary': 'Terraform init failed. Check dependencies and the module lockfile.'})
            else:
                result = command('validate', '-json', '-no-color')
                try:
                    report = json.loads(result.stdout)
                    passed = result.returncode == 0 and report['valid'] is True
                    diagnostics.extend({'severity': item['severity'], 'summary': item['summary']}
                                       for item in report.get('diagnostics', []))
                except (ValueError, TypeError, KeyError):
                    passed = False
                    diagnostics.append({'severity': 'error', 'summary': 'Terraform did not return a valid diagnostics report.'})
                checks.append({'name': 'Terraform validate', 'passed': passed})
    return {'engine': engine, 'passed': all(check['passed'] for check in checks),
            'checks': checks, 'diagnostics': diagnostics}
