#!/usr/bin/env sh
# Build the fake libsimplex shared library for the SimpleX fake-provider leg.
# Output layout: libs/libsimplex.so — exactly the file SIMPLEX_LIBS_DIR must
# point at (simplex_chat/_native.py resolves libs_dir/libsimplex.so).
set -eu
cd "$(dirname "$0")"
mkdir -p libs
cc -shared -fPIC -O1 -Wall -Wextra -pthread -o libs/libsimplex.so fake_native.c
ls -l libs/libsimplex.so
