"""Verify the predecessor and staged run before an archive commit."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from desk_prices import load


def main():
    folder = Path(sys.argv[1])
    # Exclude the new working tree folder to resolve the existing published head.
    with tempfile.TemporaryDirectory(prefix='.verify-', dir='.') as name:
        root = Path(name)
        for directory in load.run_dirs('.'):
            if directory == folder: continue
            target = root / directory
            target.mkdir(parents=True)
            shutil.copyfile(directory / 'manifest.json', target / 'manifest.json')
        chain = load.manifests(root)
        if chain:
            previous = chain[-1][0].relative_to(root)
            for file in (chain[-1][1]['files']):
                shutil.copyfile(previous / file, root / previous / file)
            load.read_runs(root, upto=chain[-1][2], newest_only=True)
        staged = root / folder
        staged.mkdir(parents=True)
        names = subprocess.check_output(['git', 'diff', '--cached', '--name-only'], text=True).splitlines()
        for path in names:
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.check_output(['git', 'show', ':' + path]))
        new_chain = load.manifests(root)
        if len(new_chain) != len(chain) + 1 or new_chain[-1][0] != staged:
            raise ValueError('staged run does not extend the published head')
        load.read_runs(root, upto=new_chain[-1][2], newest_only=True)


if __name__ == '__main__':
    main()
