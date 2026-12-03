#!/bin/sh
# Build one onefile executable with Nuitka inside a Linux build container (bmk build-exe).
#
# bmk mounts the project read-only at /src, a writable output dir at /out and its own uv
# binary at /usr/local/bin/bmk-uv, sets BMK_OWNER=<uid>:<gid> when the result must be handed
# back to that user, then runs:
#   sh /bmk/linux_build.sh <python> <name> <module:function> <nuitka requirement> [nuitka args...]
# The last line of a successful run is the one bmk parses:
#   BMK_NUITKA_RESULT glibc=<X.Y> file=<name>
# Everything else on stdout and stderr is the build log, shown when the build fails.
set -eu

python=$1
name=$2
entry=$3
nuitka_requirement=$4
shift 4

uv=/usr/local/bin/bmk-uv
export UV_CACHE_DIR=/tmp/uvcache UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

# The Debian python images have no C compiler; Nuitka needs one, and patchelf for onefile.
if ! command -v gcc >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
    apt-get update -qq >/dev/null
    apt-get install -y -qq gcc patchelf >/dev/null
fi

# manylinux ships its CPython without a shared libpython and keeps the static one packed;
# Nuitka refuses ("Automatic detection of static libpython failed") until it is unpacked.
static_libs=/opt/_internal/static-libs-for-embedding-only.tar.xz
if [ -f "$static_libs" ]; then
    (cd /opt/_internal && tar xf "$static_libs")
fi

# Copy the source: the mount is read-only and a build writes into the project directory.
mkdir -p /tmp/src
cp -a /src/. /tmp/src/
cd /tmp/src
if [ -f uv.lock ]; then
    UV_PROJECT_ENVIRONMENT=/tmp/venv "$uv" sync -q --frozen --no-dev --no-editable --python "$python"
else
    "$uv" venv -q --python "$python" /tmp/venv
    "$uv" pip install -q --python /tmp/venv/bin/python /tmp/src
fi
# bmk picks the Nuitka version, not the project, so the project's uv cooldown (exclude-newer)
# must not veto it; zstandard and ordered-set still resolve inside the project's window.
"$uv" pip install -q --python /tmp/venv/bin/python --exclude-newer-package nuitka=false \
    "$nuitka_requirement" zstandard ordered-set

module=${entry%%:*}
func=${entry#*:}
printf 'import sys\nfrom %s import %s\nsys.exit(%s())\n' "$module" "$func" "$func" >/tmp/launcher.py

/tmp/venv/bin/python -m nuitka --mode=onefile --assume-yes-for-downloads \
    --output-dir=/tmp/build --output-filename="$name" "$@" /tmp/launcher.py

/tmp/build/"$name" --version
glibc=$(/tmp/venv/bin/python -c 'import os; print(os.confstr("CS_GNU_LIBC_VERSION").split()[-1])')
cp /tmp/build/"$name" /out/"$name"
# The container runs as root (apt-get needs it); hand the file back to whoever asked for it.
if [ -n "${BMK_OWNER:-}" ]; then
    chown "$BMK_OWNER" /out/"$name"
fi
echo "BMK_NUITKA_RESULT glibc=$glibc file=$name"
