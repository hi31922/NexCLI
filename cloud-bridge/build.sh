#!/bin/sh
# Compile the private Cloud transport against the same code used by Codex CLI.
set -eu
here=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
cache=${XDG_CACHE_HOME:-"$HOME/.cache"}
dest=${1:-"$HOME/.local/lib/nexcli"}
mkdir -p "$cache" "$dest"
dest=$(CDPATH= cd -- "$dest" && pwd)
work=$(mktemp -d "$cache/nexcli-native.XXXXXX")
trap 'rm -rf "$work"' EXIT
cd "$work"

unpack() {
    mkdir "$1"
    curl -fsSL --retry 3 "https://codeload.github.com/$2" -o "$1.tar.gz"
    printf '%s  %s.tar.gz\n' "$3" "$1" | sha256sum -c -
    tar xf "$1.tar.gz" --strip-components=1 -C "$1"
}
unpack codex openai/codex/tar.gz/refs/tags/rust-v0.179.0 \
    98ef2037f59f44e1f2063ec21db3db1ea317a92c73aba212ee05a7d3227f6f57
# This unrelated workspace member isn't linked into the bridge. Use its
# pinned source archive to avoid fetching Chromium's entire submodule tree.
unpack v8 openai-oss-forks/rusty_v8/tar.gz/90a65f887a0c0f048f3784afbcb320b373c8a2e0 \
    b0b188d1f1d851abd78337818a28a15e84f143b082ce966976e9206617684373
cd codex/codex-rs
sed -i 's|^v8 = { git = .*|v8 = { path = "../../v8" }|' Cargo.toml
# The tagged workspace version differs from the 0.0.0 in its source lock.
sed -i -e '\|^source = "git+https://github.com/openai-oss-forks/rusty_v8.git?|d' \
       -e 's/"0\.0\.0"/"0.179.0"/g' -e 's/ 0\.0\.0"/ 0.179.0"/g' Cargo.lock
echo 'a9d548303024c775b5a73ace506b6346abdf0bc313e390b796e8d0690632480f  Cargo.lock' | sha256sum -c -
mkdir -p exec/src/bin/nexcli-cloud
cp "$here/main.rs" exec/src/bin/nexcli-cloud.rs
sed 's/codex_app_server::in_process::EmbeddedNetworkPolicy/codex_app_server_client::EmbeddedNetworkPolicy/' \
    cli/src/cloud_config.rs > exec/src/bin/nexcli-cloud/cloud_config.rs
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$work/target"}
export CARGO_PROFILE_RELEASE_DEBUG=0 CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
export CARGO_PROFILE_RELEASE_OPT_LEVEL=s CARGO_PROFILE_RELEASE_STRIP=symbols
export CARGO_NET_GIT_FETCH_WITH_CLI=true
# Alpine's bzip2-dev may expose the shared library without the static archive
# that musl needs. Use the copy bundled with the locked bzip2-sys crate.
export BZIP2_NO_PKG_CONFIG=1
cargo build --release --locked -p codex-exec --bin nexcli-cloud -j "${CARGO_BUILD_JOBS:-4}"
install -m 644 ../LICENSE "$dest/CODEX-LICENSE"
install -m 644 ../NOTICE "$dest/CODEX-NOTICE"
install -m 755 "$CARGO_TARGET_DIR/release/nexcli-cloud" "$dest/.nexcli-cloud.$$"
mv -f "$dest/.nexcli-cloud.$$" "$dest/nexcli-cloud"
printf 'Installed %s/nexcli-cloud\n' "$dest"
