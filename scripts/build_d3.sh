#!/usr/bin/env bash
# Rebuild the part of D3 that the map uses: src/codestrata/reporting/assets/d3-subset.js.
# Needs Node.js and the npm registry. Usage: engine/scripts/build_d3.sh
#
# All packages in the result are under the ISC license. d3-ease is not (BSD-3-Clause), so the map
# has its own easing. d3-zoom loads d3-transition, which loads d3-ease, only for animated zooms.
# The map animates by itself, so a stand-in takes the place of d3-transition.
set -euo pipefail

TARGET="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/src/codestrata/reporting/assets/d3-subset.js"
WORK="$(mktemp -d)"
trap 'rm -r "$WORK"' EXIT
cd "$WORK"

npm init --yes > /dev/null
npm install --silent --ignore-scripts --save-exact d3-hierarchy@3.1.3 d3-zoom@3.0.1 \
  d3-selection@3.0.1 d3-interpolate@3.0.2 d3-dispatch@3.0.2 d3-drag@3.0.1 d3-color@3.1.1
# Its binary comes in a package of its own, so it needs no install script.
npm install --silent --ignore-scripts --save-exact esbuild@0.28.2

cat > no-transition.js <<'JS'
import { selection } from "d3-selection";
export function interrupt() {}
selection.prototype.interrupt = function () { return this; };
JS
cat > entry.js <<'JS'
export { hierarchy, pack } from "d3-hierarchy";
export { interpolateZoom } from "d3-interpolate";
export { select } from "d3-selection";
export { zoom, zoomIdentity } from "d3-zoom";
JS

npx esbuild entry.js --bundle --minify --format=iife --global-name=d3 --target=es2020 \
  --legal-comments=none --alias:d3-transition=./no-transition.js --log-level=warning \
  --metafile=meta.json --outfile=bundle.js
if grep -qE 'node_modules/d3-(ease|transition|timer)/' meta.json; then
  echo "A package that is not wanted is in the result." >&2
  exit 1
fi
{
  echo "/*! Parts of D3 (d3js.org), made by scripts/build_d3.sh of the engine from d3-hierarchy 3.1.3,"
  echo "d3-zoom 3.0.1, d3-selection 3.0.1, d3-interpolate 3.0.2, d3-dispatch 3.0.2, d3-drag 3.0.1"
  echo "and d3-color 3.1.1."
  echo
  cat node_modules/d3-zoom/LICENSE
  echo "*/"
  cat bundle.js
} > d3-subset.js
cp d3-subset.js "$TARGET"
wc -c "$TARGET"
