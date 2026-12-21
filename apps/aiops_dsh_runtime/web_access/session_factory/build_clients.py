"""只重建两个批准的 client；source 必须是任务副本，tooling 为已安装的锁定依赖。"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess

OWNER = Path(__file__).resolve().parent
PACKAGES = ('packages/api/session-controller', 'packages/client/ui-session')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--tooling', required=True, type=Path)
    args = parser.parse_args()
    source, tooling = args.source.resolve(), args.tooling.resolve()
    if source == Path('/tmp/dsh-web-research-source.qBbZsy'):
        parser.error('只读 research source 禁止作为 output')
    subprocess.run(['node', str(OWNER / 'emit_types.mjs'), str(source), str(tooling)], check=True, timeout=60)
    env = {**os.environ, 'DSH_CLIENT_COMMIT_HASH': '332895e', 'NODE_ENV': 'production'}
    for package in PACKAGES:
        directory = source / package
        shutil.copyfile(OWNER / 'client-only.config.ts', directory / 'tsdown.m2a.config.ts')
        subprocess.run([str(tooling / 'node_modules/.bin/tsdown'), '--config-loader', 'native',
                        '--config', 'tsdown.m2a.config.ts'], cwd=directory, env=env, check=True, timeout=60)


if __name__ == '__main__':
    main()
