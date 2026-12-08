#!/bin/bash
# Download the board libraries (npm tarballs, pinned versions) into /tmp/cgpkg; then tools/copy_vendor.sh
# copies what the widget needs into web/vendor. Versions in use: chessground 9.2.1, chessops 0.15.2.
set -e
CG=9.2.1
CO=0.15.2
W=/tmp/cgpkg
rm -rf "$W" && mkdir -p "$W" && cd "$W"
get() {  # name version folder
  url=$(curl -s -A humanboard/0.2 "https://registry.npmjs.org/${1/\//%2F}/$2" | python3 -c 'import json,sys; print(json.load(sys.stdin)["dist"]["tarball"])')
  mkdir -p "$W/$3" && curl -sL -A humanboard/0.2 "$url" | tar xz -C "$W/$3"
  echo "$1 $2"
}
get chessground "$CG" chessground
get chessops "$CO" chessops
# @badrap/result: the version chessops itself asks for
RES=$(python3 -c 'import json; print(json.load(open("'"$W"'/chessops/package/package.json"))["dependencies"]["@badrap/result"].lstrip("^~"))')
get @badrap/result "$RES" result
du -sh "$W"/*
