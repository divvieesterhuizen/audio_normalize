#!/bin/sh
# Linux: run this (double-click -> "Run", or right-click -> "Run as a Program")
# to add "Audio Normalize" to your app menu and Desktop. A message box confirms
# when it's done. After that, open the program from there - no terminal needed.
cd "$(dirname "$0")" || exit 1
exec ./normalize.sh --create-shortcut
