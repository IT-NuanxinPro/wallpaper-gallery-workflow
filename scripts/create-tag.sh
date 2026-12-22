#!/bin/bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

main() {
    local project_root="${1:-.}"
    local commit_msg="${2:-chore: update wallpapers [$(TZ='Asia/Shanghai' date +'%Y-%m-%d')]}"
    local tag_file="${NEW_TAG_FILE:-/tmp/new_tag.txt}"
    local pending_tag=""
    if [ -f "$tag_file" ]; then
        pending_tag=$(cat "$tag_file")
        rm "$tag_file"
    fi
    cd "$project_root"

    git config user.name "github-actions[bot]"
    git config user.email "github-actions[bot]@users.noreply.github.com"
    git fetch --tags --quiet
    local target=HEAD
    if [ -n "$(git status --porcelain)" ]; then
        git add .
        git commit -m "$commit_msg"
    else
        local existing_tag
        existing_tag=$(git tag --points-at HEAD | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ { if (!found++) print }')
        if [ -z "$existing_tag" ] && [ -n "$pending_tag" ]; then
            existing_tag="$pending_tag"
            if [[ ! "$existing_tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || ! git merge-base --is-ancestor "$existing_tag" HEAD; then
                existing_tag=""
            fi
        fi
        if [ -z "$existing_tag" ]; then
            echo "没有新的图片变更，无需创建版本"
            return
        fi
        target="$existing_tag"
    fi
    git push

    local new_tag
    new_tag=$(node "$SCRIPT_DIR/lib/reserve-release-tag.mjs" "$PWD" "$target")
    printf '%s\n' "$new_tag" > "$tag_file"
    echo "✅ 已保留发布版本: $new_tag"
}

main "$@"
