#!/usr/bin/env bash
set -euo pipefail
export ANDROID_NDK_ROOT="$ANDROID_HOME/ndk/27.0.11718014"
python -m venv "$HOME/cw-wheel-venv"
"$HOME/cw-wheel-venv/bin/python" -m pip install cibuildwheel==3.3.1 patchelf wheel
rustup target add aarch64-linux-android
mkdir -p "$HOME/cw-wheel-cache/cibuildwheel"
bin="$ANDROID_NDK_ROOT/toolchains/llvm/prebuilt/linux-x86_64/bin"
cd "$HOME/cw-wheel-cache"
mkdir -p src wheelhouse
test -s libffi.tar.gz || curl -fsSL --retry 2 --connect-timeout 15 -o libffi.tar.gz https://github.com/libffi/libffi/releases/download/v3.4.8/libffi-3.4.8.tar.gz
echo 'bc9842a18898bfacb0ed1252c4febcc7e78fa139fd27fdc7a3e30d9d9356119b  libffi.tar.gz' | sha256sum -c
test -s openssl.tar.gz || curl -fsSL --retry 2 --connect-timeout 15 -o openssl.tar.gz https://github.com/openssl/openssl/releases/download/openssl-3.6.2/openssl-3.6.2.tar.gz
curl -fsSL --retry 2 --connect-timeout 15 -o openssl.sha256 https://github.com/openssl/openssl/releases/download/openssl-3.6.2/openssl-3.6.2.tar.gz.sha256
printf '%s  %s\n' "$(cut -d ' ' -f1 openssl.sha256)" openssl.tar.gz | sha256sum -c
python3 - <<'PY'
import hashlib,json, pathlib, urllib.request
for pkg,version in (('cffi','2.0.0'),('cryptography','50.0.2')):
    with urllib.request.urlopen(f'https://pypi.org/pypi/{pkg}/{version}/json',timeout=20) as response:
        item=next(f for f in json.load(response)['urls'] if f['packagetype']=='sdist')
    with urllib.request.urlopen(item['url'],timeout=60) as response:
        data=response.read()
    assert hashlib.sha256(data).hexdigest()==item['digests']['sha256']
    pathlib.Path('src',item['filename']).write_bytes(data)
PY
export ANDROID_API_LEVEL=24
export CIBW_TEST_SKIP='*'
export CIBW_CACHE_PATH="$HOME/cw-wheel-cache/cibuildwheel"
export CIBW_BUILD_VERBOSITY=1
for flavor in arm64_v8a; do
    case "$flavor" in
        arm64_v8a) target=aarch64-linux-android; openssl_config=android-arm64 ;;
    esac
    prefix="$HOME/cw-wheel-cache/$flavor"
    mkdir -p "$prefix"
    if ! test -f "$prefix/deps/lib/libssl.a"; then
    tar -xf libffi.tar.gz -C "$prefix"
    tar -xf openssl.tar.gz -C "$prefix"
    (
        cd "$prefix/libffi-3.4.8"
        env CC="$bin/${target}24-clang" AR="$bin/llvm-ar" RANLIB="$bin/llvm-ranlib" \
            CFLAGS=-fPIC ./configure --host="$target" --build=x86_64-pc-linux-gnu \
               --prefix="$prefix/deps" --disable-shared --enable-static
        make -j4
        make install
    )
    (
        cd "$prefix/openssl-3.6.2"
        export PATH="$bin:$PATH"
        ./Configure "$openssl_config" -D__ANDROID_API__=24 --prefix="$prefix/deps" \
            --libdir=lib no-tests no-shared no-module -fPIC
        make -j4 build_libs
        make install_dev
    )
    fi
    wheel="$HOME/cw-wheel-venv/bin/cibuildwheel"
    build="cp313-android_$flavor"
    python_name="python-3.13.11-$target.tar.gz"
    test -s "$CIBW_CACHE_PATH/$python_name" || curl -fsSL --retry 2 -o "$CIBW_CACHE_PATH/$python_name" "https://repo.maven.apache.org/maven2/com/chaquo/python/python/3.13.11/$python_name"
    echo "4dab0039fbdce71994b5636bdf1df2dc1d9ec3f7c5b92d24eccfae3f4a986d1e  $CIBW_CACHE_PATH/$python_name" | sha256sum -c
    mkdir -p "$prefix/python-headers"
    python3 - "$CIBW_CACHE_PATH/$python_name" "$prefix/python-headers" <<'PY'
import pathlib,sys,tarfile
root=pathlib.Path(sys.argv[2])
with tarfile.open(sys.argv[1]) as archive:
    for item in archive:
        name=pathlib.Path(item.name).name
        if (name.startswith('_sysconfigdata') and name.endswith('.py')) or name in ('libpython3.13.so','libpython3.so'):
            (root/name).write_bytes(archive.extractfile(item).read())
        parts=pathlib.PurePosixPath(item.name).parts
        if item.isfile() and 'include' in parts:
            path=root.joinpath(*parts[parts.index('include'):])
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(archive.extractfile(item).read())
assert (root/'libpython3.13.so').is_file()
assert list(root.glob('_sysconfigdata*.py'))
PY
    cargo_target=$(printf %s "$target" | tr "[:lower:]-" "[:upper:]_")
    export CIBW_ENVIRONMENT="PKG_CONFIG=pkg-config PKG_CONFIG_PATH=$prefix/deps/lib/pkgconfig CPATH=$prefix/deps/include:$prefix/python-headers/include/python3.13 LIBRARY_PATH=$prefix/deps/lib CFFI_FORCE_STATIC=$prefix/deps/lib/libffi.a OPENSSL_DIR=$prefix/deps OPENSSL_STATIC=1 MATURIN_PYTHON_SYSCONFIGDATA_DIR=$prefix/python-headers PYO3_CROSS_LIB_DIR=$prefix/python-headers MATURIN_PEP517_ARGS=--interpreter=python3.13 CARGO_BUILD_TARGET=$target CARGO_TARGET_${cargo_target}_LINKER=$bin/${target}24-clang"
    if ! test -f "wheelhouse/cffi-2.0.0-cp313-cp313-android_24_$flavor.whl"; then
        tar -xf src/cffi-2.0.0.tar.gz -C "$prefix"
        export CW_FFI_LIBDIR="$prefix/deps/lib"
        python3 - "$prefix/cffi-2.0.0/setup.py" <<'PY'
from pathlib import Path
import sys
path=Path(sys.argv[1])
old=path.read_text()
assert 'library_dirs = []' in old
path.write_text(old.replace('library_dirs = []', 'library_dirs = [os.environ["CW_FFI_LIBDIR"]]'))
PY
        export CIBW_ENVIRONMENT="$CIBW_ENVIRONMENT CW_FFI_LIBDIR=$CW_FFI_LIBDIR"
        "$wheel" --only "$build" --output-dir wheelhouse "$prefix/cffi-2.0.0"
    fi
    test -n "$(find wheelhouse -name "cryptography-50.0.2-*-android_24_$flavor.whl" -print -quit)" || "$wheel" --only "$build" --output-dir wheelhouse src/cryptography-50.0.2.tar.gz
done
mkdir -p fixed-arm unpack-arm
wheel="$HOME/cw-wheel-venv/bin/wheel"
"$wheel" unpack wheelhouse/cryptography-50.0.2-*-android_24_arm64_v8a.whl --dest unpack-arm
module=unpack-arm/cryptography-50.0.2/cryptography/hazmat/bindings/_rust.abi3.so
patch="$HOME/cw-wheel-venv/bin/patchelf"
if ! "$patch" --print-needed "$module" | grep -Fx libpython3.13.so; then
    "$patch" --page-size 16384 --add-needed libpython3.13.so "$module"
fi
"$patch" --print-needed "$module" | grep -Fx libpython3.13.so
"$wheel" pack unpack-arm/cryptography-50.0.2 --dest-dir fixed-arm
cp wheelhouse/cffi-*.whl fixed-arm/
sha256sum fixed-arm/*.whl
