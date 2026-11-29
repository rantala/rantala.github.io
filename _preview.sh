#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

install_build_dependencies() {
    if ! command -v apt-get >/dev/null; then
        printf 'Install the development headers for your Ruby and a C build toolchain.\n' >&2
        return 1
    fi
    sudo apt-get install ruby-dev build-essential
}

case "${1:-}" in
    --setup) install_build_dependencies ;;
    "") ;;
    *) printf 'Run %s [--setup]\n' "${0##*/}" >&2; exit 2 ;;
esac

export BUNDLE_PATH="${BUNDLE_PATH:-$HOME/.local/share/rantala-jekyll}"
bundler=bundle
if ! command -v "$bundler" >/dev/null; then
    bundler=bundle3.2
fi

if ! "$bundler" check; then
    if ! ruby -rmkmf -e '' >/dev/null 2>&1; then
        install_build_dependencies
        ruby -rmkmf -e ''
    fi
    "$bundler" install
fi

preview_dir=$(mktemp -d)
trap 'rm -rf -- "$preview_dir"' EXIT

"$bundler" exec jekyll serve --drafts --watch --host 127.0.0.1 --port 4000 \
    --destination "$preview_dir"
