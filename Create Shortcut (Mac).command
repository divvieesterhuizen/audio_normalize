#!/bin/sh
# macOS: double-click to add "Audio Normalize" to your Applications folder and
# Desktop. After that, open the program from there - no Terminal needed.
cd "$(dirname "$0")" || exit 1
./normalize.sh --create-shortcut
rc=$?
echo
if [ $rc -eq 0 ]; then
    open -R "$HOME/Applications/Audio Normalize.app"   # show it in Finder
    echo "Done. You can close this window."
else
    echo "Something went wrong (details above)."
fi
