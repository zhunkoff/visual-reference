#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

cd "$(dirname "$0")/../build-env"
label=io.github.zhunkoff.world-illustrated.build-env.recipe-sha256
if command -v sha256sum >/dev/null 2>&1; then
    checksum=(sha256sum)
else
    checksum=(shasum -a 256)
fi
if stat -c '%a' . >/dev/null 2>&1; then
    file_mode=(stat -c '%a')
else
    file_mode=(stat -f '%Lp')
fi

# Hash relative paths and file content, never the generated image reference.
# Include executable bits and symlink targets for additional recipe inputs.
digest=$(find . \( -type f -o -type l \) ! -path './image.lock' ! -name '.DS_Store' -print0 \
    | sort -z \
    | while IFS= read -r -d '' path; do
        printf '%s\0' "$path"
        if [[ -L "$path" ]]; then
            printf 'symlink\0'
            readlink "$path" | "${checksum[@]}" | cut -d ' ' -f 1 || exit 1
        else
            mode=$("${file_mode[@]}" "$path") || exit 1
            if (( 8#$mode & 0111 )); then
                printf 'executable\0'
            else
                printf 'file\0'
            fi
            "${checksum[@]}" < "$path" | cut -d ' ' -f 1 || exit 1
        fi
    done | "${checksum[@]}" | cut -d ' ' -f 1)
expected="sha256:$digest"

case "${1:-}" in
    label)
        [[ $# == 1 ]]
        printf '%s=%s\n' "$label" "$expected"
        ;;
    verify)
        [[ $# == 2 ]]
        image=$2
        if ! docker image inspect "$image" >/dev/null 2>&1; then
            docker pull --platform linux/amd64 "$image"
        fi
        actual=$(docker image inspect --format "{{.Os}}/{{.Architecture}} {{index .Config.Labels \"$label\"}}" "$image")
        if [[ "$actual" != "linux/amd64 $expected" ]]; then
            printf 'Build environment %s does not match the current linux/amd64 recipe.\nExpected: linux/amd64 %s\nFound: %s\n' \
                "$image" "$expected" "$actual" >&2
            exit 1
        fi
        ;;
    *)
        echo 'Usage: build-env-recipe.sh label | verify IMAGE' >&2
        exit 1
        ;;
esac
