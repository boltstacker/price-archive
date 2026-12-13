#!/bin/sh
set -eu
script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# Arguments: prepare REMOTE FORCE NOW_MS [FIRST_INSTALL], or publish RUN_FOLDER.
case "$1" in
prepare)
  remote=$2 force=$3 now=$4 first_install=${5:-false}
  git init -q -b data-desk
  git remote add origin "$remote"
  if ! git ls-remote --exit-code origin refs/heads/data-desk >/dev/null 2>&1; then
    if [ "$first_install" = true ]; then printf '%s\n' true; exit 0; fi
    printf '%s\n' 'price archive branch is missing; explicit first install required' >&2
    exit 1
  fi
  git fetch -q --filter=blob:none --depth=2 origin data-desk
  manifest=$(git diff-tree --root --no-commit-id --diff-filter=A --name-only -r FETCH_HEAD | grep '^runs/.*/manifest.json$')
  test -n "$manifest"
  git show "FETCH_HEAD:$manifest" > newest-manifest.json
  due=$(python3 -c 'import json,sys; m=json.load(open("newest-manifest.json")); last=m.get("last_stored_started_ms"); print(str(last is None or int(sys.argv[1])-int(last) >= 12*3600000).lower())' "$now")
  if [ "$due" = false ] && [ "$force" != true ]; then
    printf '%s\n' false
    exit 0
  fi
  git sparse-checkout init --no-cone
  git ls-tree -r --name-only FETCH_HEAD runs | sed -n 's#^\(runs/[^/]*/[^/]*/[^/]*/[^/]*/manifest.json\)$#/\1#p' > .git/info/sparse-checkout
  printf '/%s/\n' "${manifest%/manifest.json}" >> .git/info/sparse-checkout
  git checkout -q -B data-desk FETCH_HEAD
  printf '%s\n' true
  ;;
publish)
  folder=$2
  git add --sparse "$folder"
  FOLDER="$folder" python3 - <<'PY'
import json, os, pathlib, subprocess
folder = pathlib.Path(os.environ['FOLDER'])
manifest = json.loads(subprocess.check_output(['git', 'show', ':' + str(folder / 'manifest.json')]))
expected = {str(folder / name) for name in manifest['files']} | {str(folder / 'manifest.json')}
staged = set(subprocess.check_output(['git', 'diff', '--cached', '--name-only'], text=True).splitlines())
if staged != expected: raise SystemExit('unexpected staged files')
PY
  PYTHONPATH="${script_dir%/desk_prices}${PYTHONPATH:+:$PYTHONPATH}" python3 "$script_dir/verify_publish.py" "$folder"
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
  git commit -q -m 'desk price archive'
  git push -q origin HEAD:data-desk
  ;;
*) exit 2 ;;
esac
