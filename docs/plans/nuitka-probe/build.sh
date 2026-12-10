#!/bin/sh
# Probe P1: Nuitka onefile build of a CLI inside a container.
# Mounts: /src (project, read-only), /out (writable), /usr/local/bin/uv (read-only).
# Args: $1 = interpreter spec: a path to python, or "uv:3.15" for uv's python-build-standalone.
#       $2 = console script name, $3 = "module:function" entry.
set -eu
spec=$1
name=$2
entry=$3
export UV_CACHE_DIR=/tmp/uvcache UV_PYTHON_INSTALL_DIR=/tmp/uvpython UV_LINK_MODE=copy
start=$(date +%s)
if ! command -v gcc >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
    apt-get update -qq >/dev/null && apt-get install -y -qq gcc patchelf >/dev/null
fi
# manylinux ships its CPython without a shared libpython; Nuitka links the static one, which the
# image keeps packed (Nuitka's own error names this tarball).
if [ -f /opt/_internal/static-libs-for-embedding-only.tar.xz ]; then
    (cd /opt/_internal && tar xf static-libs-for-embedding-only.tar.xz)
fi
gcc_version=$(gcc -dumpfullversion 2>/dev/null || echo none)
patchelf_version=$(patchelf --version 2>/dev/null || echo none)
echo "PROBE gcc $gcc_version patchelf $patchelf_version"
case "$spec" in
    uv:*)
        uv python install "${spec#uv:}" >/dev/null 2>&1
        python=$(uv python find "${spec#uv:}")
        ;;
    *) python=$spec ;;
esac
echo "PROBE interpreter: $python"
"$python" -c 'import sys, os, sysconfig
print("PROBE python", sys.version.split()[0], "glibc", os.confstr("CS_GNU_LIBC_VERSION"),
      "shared", sysconfig.get_config_var("Py_ENABLE_SHARED"))'
uv venv -q --python "$python" /tmp/venv
mkdir -p /tmp/src && cp -a /src/. /tmp/src/
uv pip install -q --python /tmp/venv/bin/python /tmp/src "nuitka>=4.4.1" zstandard ordered-set
module=${entry%%:*}
func=${entry#*:}
printf 'import sys\nfrom %s import %s\nsys.exit(%s())\n' "$module" "$func" "$func" >/tmp/launcher.py
/tmp/venv/bin/python -m nuitka --version | head -1 | sed 's/^/PROBE nuitka /'
if ! /tmp/venv/bin/python -m nuitka --mode=onefile --assume-yes-for-downloads \
    --output-dir=/tmp/build --output-filename="$name" /tmp/launcher.py >/tmp/nuitka.log 2>&1; then
    echo "PROBE BUILD FAILED"
    tail -40 /tmp/nuitka.log
    exit 1
fi
end=$(date +%s)
echo "PROBE build seconds $((end - start))"
ls -l "/tmp/build/$name" | awk '{print "PROBE size", $5}'
"/tmp/build/$name" --version && echo "PROBE smoke rc=0"
cp "/tmp/build/$name" /out/
echo "PROBE DONE"
