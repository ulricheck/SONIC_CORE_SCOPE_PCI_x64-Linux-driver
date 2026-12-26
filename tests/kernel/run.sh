#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
# The PCM code as a program, no card and no kernel module.
set -e
cd "$(dirname "$0")"
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
${CC:-cc} -std=gnu11 -Wall -Wno-unused-function -Wno-sign-compare -fsanitize=address,undefined -g -I. -o "$out/test" test_bridge.c -lm
ASAN_OPTIONS=detect_leaks=0 "$out/test"   # the test itself never frees its card
