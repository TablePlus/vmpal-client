#!/bin/sh
# Test the three clients against a local stub and run the workspace tests.
set -eu
tests=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python=
for each in ${PYTHON:-} python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    if "$each" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then python=$each; break; fi
done
[ -n "$python" ] || { echo "It needs Python 3.10 or newer (brew install python)." >&2; exit 1; }
export NODE="${NODE:-$(command -v node || true)}" PYTHONDONTWRITEBYTECODE=1
# Node.js runs TypeScript by itself since 22.18.
"${NODE:-node}" -e 'process.exit(process.features.typescript ? 0 : 1)' 2>/dev/null || { echo "It needs Node.js 22.18 or newer (NODE names it)." >&2; exit 1; }
(cd "$tests/../Go" && go test ./...)
PYTHONPATH="$tests/../Python/src" "$python" -m unittest discover -s "$tests" -p 'test_*.py'
"${NODE:-node}" --test "$tests/../TypeScript/tests/"*.test.ts
exec "$python" "$tests/libraries.py" --offline
