#!/bin/sh
# Builds AgentBridge.app next to this file (both Mac processors, ad-hoc signed). The result is
# committed: installing needs no compiler. Rebuild only when helper.c or Info.plist change:
# macOS may ask people for the permissions again after a new build.
set -e
cd "$(dirname "$0")"
rm -rf AgentBridge.app
mkdir -p AgentBridge.app/Contents/MacOS
cp Info.plist AgentBridge.app/Contents/
clang -Wall -Wextra -Werror -Os -arch arm64 -arch x86_64 -mmacosx-version-min=11.0 \
    -o AgentBridge.app/Contents/MacOS/AgentBridge helper.c
codesign --force --sign - AgentBridge.app
codesign --verify --strict AgentBridge.app
