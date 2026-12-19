#!/bin/sh
# macOS: double-click to download the newest version of Audio Normalize from
# GitHub. Your shortcut keeps working; just reopen the program afterwards.
cd "$(dirname "$0")" || exit 1
./normalize.sh --update
rc=$?
echo
if [ $rc -eq 0 ]; then
    echo "Done. You can close this window."
else
    echo "The update did not finish (details above)."
fi
