#!/bin/sh
# Linux: run this (double-click -> "Run", or right-click -> "Run as a Program")
# to download the newest version of Audio Normalize from GitHub. A message box
# confirms when it's done. Your shortcut keeps working.
cd "$(dirname "$0")" || exit 1
exec ./normalize.sh --update
