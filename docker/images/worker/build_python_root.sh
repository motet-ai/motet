#!/bin/sh
# Motet - Build a platform-owned Python root from the official image's /usr/local
#
# Copyright (c) 2024-2026 Motet Contributors
# Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
#
# Usage (in a stage FROM the pinned official python:<minor>-slim image, with
# patchelf installed):
#   build_python_root.sh /opt/python/3.14
#
# Copies the image's CPython (/usr/local) to the root and makes it stand on
# its own there, so the same bytes run in a Docker base image and in a
# Firecracker guest whose distribution is not the image's:
#   - every shared library the interpreter and its extension modules load,
#     other than glibc, is copied into <root>/lib (OpenSSL, SQLite, libffi,
#     zlib, zstd, bz2, lzma, readline, ncurses, uuid, gdbm, db) with its
#     Debian copyright file under <root>/share/licenses;
#   - the extension modules and the copied libraries get a RUNPATH into
#     <root>/lib, so nothing needs LD_LIBRARY_PATH (the interpreter's own
#     RUNPATH is already $ORIGIN/../lib);
#   - the build's recorded prefix (sysconfig data, pkg-config, python-config,
#     script shebangs) names the root;
#   - Tk (_tkinter, tkinter, idlelib) is removed: the slim image carries no
#     Tcl/Tk for it;
#   - pip leaves site-packages: the root is the interpreter and its standard
#     library, nothing a bundle shares. `python -m venv` and ensurepip still
#     install pip from the wheel the standard library bundles;
#   - the standard library is compiled to unchecked-hash .pyc files, so a
#     process on a read-only root does not compile it at every start.
# The script ends by running the interpreter with an empty environment and
# fails when a module does not import or a library resolves outside the root.
set -eu

ROOT="$1"
SRC=/usr/local
PY="${ROOT}/bin/python3"

mkdir -p "$(dirname "${ROOT}")"
cp -a "${SRC}" "${ROOT}"
VERSION="$("${PY}" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
STDLIB="${ROOT}/lib/python${VERSION}"

# pip and its scripts: not part of the interpreter.
rm -rf "${STDLIB}/site-packages/pip" "${STDLIB}"/site-packages/pip-*.dist-info
rm -f "${ROOT}/bin/pip" "${ROOT}/bin/pip3" "${ROOT}/bin/pip${VERSION}"
# Tk: the slim image builds _tkinter and ships no Tcl/Tk for it to load.
rm -rf "${STDLIB}"/lib-dynload/_tkinter*.so "${STDLIB}/tkinter" "${STDLIB}/idlelib" "${STDLIB}/turtledemo"
rm -f "${ROOT}/bin/idle" "${ROOT}/bin/idle3" "${ROOT}/bin/idle${VERSION}"
find "${ROOT}" -name __pycache__ -type d -prune -exec rm -rf {} +

# The libraries the interpreter loads from the distribution, glibc excepted
# (every guest and base image has its own, and glibc is not relocatable).
is_glibc() {
    case "$(basename "$1")" in
        libc.so.*|libm.so.*|libdl.so.*|libpthread.so.*|librt.so.*|libutil.so.*|libresolv.so.*|ld-linux*) return 0 ;;
        *) return 1 ;;
    esac
}
elf_files() {
    echo "${ROOT}/bin/python${VERSION}"
    find "${ROOT}/lib" -maxdepth 1 -name 'libpython*.so*' -type f
    find "${STDLIB}/lib-dynload" -name '*.so' -type f
}
mkdir -p "${ROOT}/share/licenses"
for elf in $(elf_files); do
    ldd "${elf}" | awk '$2 == "=>" && $3 ~ /^\// {print $3}'
done | sort -u | while read -r lib; do
    case "${lib}" in "${ROOT}"/*|"${SRC}"/*) continue ;; esac
    if is_glibc "${lib}"; then continue; fi
    real="$(readlink -f "${lib}")"
    cp "${real}" "${ROOT}/lib/$(basename "${lib}")"
    package="$(dpkg -S "${real}" 2>/dev/null | head -n 1 | cut -d: -f1)"
    if [ -n "${package}" ] && [ -f "/usr/share/doc/${package}/copyright" ]; then
        mkdir -p "${ROOT}/share/licenses/${package}"
        cp "/usr/share/doc/${package}/copyright" "${ROOT}/share/licenses/${package}/copyright"
    fi
done

# RUNPATH: extension modules find <root>/lib two directories up, the copied
# libraries find each other beside themselves.
find "${STDLIB}/lib-dynload" -name '*.so' -type f -exec patchelf --set-rpath '$ORIGIN/../..' {} +
find "${ROOT}/lib" -maxdepth 1 -name '*.so*' -type f -exec patchelf --set-rpath '$ORIGIN' {} +

# The prefix the build recorded.
grep -rlI --exclude-dir=site-packages -e "${SRC}" "${ROOT}/bin" "${ROOT}/lib/pkgconfig" \
        "${STDLIB}"/_sysconfigdata_*.py "${STDLIB}"/_sysconfig_vars_*.json "${STDLIB}"/config-*/Makefile \
        "${STDLIB}"/config-*/python-config.py 2>/dev/null \
    | while read -r file; do sed -i "s|${SRC}|${ROOT}|g" "${file}"; done

# Precompiled standard library; unchecked-hash needs no source mtime, so the
# files are the same bytes on every build. -B: the modules compileall imports
# itself would otherwise get timestamp .pyc first, which it then keeps.
env -i "${PY}" -B -m compileall -q --invalidation-mode unchecked-hash "${STDLIB}" >/dev/null

# Proof: an empty environment, every module that wraps a copied library, and
# no library resolved outside the root but glibc.
env -i "${PY}" -c "
import bz2, ctypes, curses, dbm.gnu, dbm.ndbm, hashlib, lzma, readline, sqlite3, ssl, sys, sysconfig, uuid, venv, zlib
from compression import zstd
import ensurepip
assert sys.prefix == '${ROOT}', sys.prefix
assert sysconfig.get_config_var('prefix') == '${ROOT}', sysconfig.get_config_var('prefix')
assert ssl.OPENSSL_VERSION and sqlite3.sqlite_version and ensurepip.version()
print('python', sys.version.split()[0], '|', ssl.OPENSSL_VERSION, '| sqlite', sqlite3.sqlite_version)
"
outside="$(for elf in $(elf_files) $(find "${ROOT}/lib" -maxdepth 1 -name '*.so*' -type f); do
    ldd "${elf}" | awk '$2 == "=>" {print $3 == "not" ? "missing:" $1 : $3}'
done | sort -u | while read -r lib; do
    case "${lib}" in "${ROOT}"/*) continue ;; missing:*) echo "${lib}"; continue ;; esac
    if ! is_glibc "${lib}"; then echo "${lib}"; fi
done)"
if [ -n "${outside}" ]; then
    echo "build_python_root: libraries resolved outside ${ROOT}:" >&2
    echo "${outside}" >&2
    exit 1
fi
