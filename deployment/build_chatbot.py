"""Rebuild the Lambda ZIP using already installed Linux/Python 3.12 dependencies."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import zipfile


ROOT = Path(__file__).resolve().parents[1]
MODULES = ('lambda_script.py', 'web_research.py', 'openai_provider.py', 'async_research.py', 'bond_returns.py')


def build(dependencies):
    for module in ('openai', 'boto3', 'botocore', 'pydantic_core', 'jiter'):
        if not (dependencies / module).is_dir():
            raise RuntimeError('Install the Linux Python 3.12 dependencies described in README.md first.')
    binaries = list((dependencies / 'pydantic_core').glob('*.so')) + list((dependencies / 'jiter').glob('*.so'))
    if len(binaries) < 2 or any('cpython-312-x86_64-linux-gnu' not in path.name for path in binaries):
        raise RuntimeError('The Lambda build requires Linux x86_64 / Python 3.12 native dependencies.')
    for name in MODULES:
        shutil.copyfile(ROOT / 'ai_chatbot_lambda' / name, dependencies / name)
    (dependencies / 'lambda_function.py').write_text('from lambda_script import lambda_handler\n')
    output = ROOT / 'build/openai-chatbot-py312-x86_64.zip'
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for source in sorted(dependencies.rglob('*')):
            relative = source.relative_to(dependencies)
            if (not source.is_file() or source.is_symlink() or '__pycache__' in relative.parts
                    or '.git' in relative.parts or source.suffix == '.pyc' or source.name.startswith('.env')):
                continue
            archive.write(source, str(relative))
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = {'archive': output.name, 'archiveSha256': digest(output),
                'runtime': 'python3.12', 'architecture': 'x86_64',
                'sourceSha256': {name: digest(ROOT / 'ai_chatbot_lambda' / name) for name in MODULES}}
    destination = ROOT / 'build/deployment-manifest.json'
    destination.write_text(json.dumps(manifest, indent=2) + '\n')
    print('Prepared Lambda ZIP:', output.relative_to(ROOT))
    print('Manifest:', destination.relative_to(ROOT))
    print('SHA256:', manifest['archiveSha256'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dependencies', type=Path, default=ROOT / 'build/aws-deploy-py312-x86_64')
    args = parser.parse_args()
    build(args.dependencies.resolve())
