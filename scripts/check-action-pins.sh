#!/usr/bin/env bash
# Checks that each GitHub Action in .github/workflows is pinned to a full
# commit SHA, with the version in a comment.
#
# - Each `uses:` line must name `owner/repo@<40 hex characters>`.
# - The line has the version in a comment, for example `# v7.0.1`.
#
# A local action or workflow (`uses: ./path` or `uses: $/path`) needs no SHA.
set -euo pipefail
cd "$(dirname "$0")/.."

failed=0
fail() {
    echo "$1" >&2
    failed=1
}

checked=0
for file in .github/workflows/*.yml .github/workflows/*.yaml; do
    [ -e "$file" ] || continue
    while IFS= read -r match; do
        line=${match%%:*}
        text=${match#*:}
        # The value after `uses:`, with no quotes.
        value=$(printf '%s\n' "$text" | sed -E 's/^[[:space:]-]*uses:[[:space:]]*//; s/[[:space:]]*#.*$//; s/["'\'']//g')
        case "$value" in
            ./* | \$/*) continue ;;
        esac
        checked=$((checked + 1))
        if ! printf '%s\n' "$value" | grep -Eq '^[^@[:space:]]+@[0-9a-f]{40}$'; then
            fail "$file:$line: the action is not pinned to a full commit SHA: $value"
            continue
        fi
        if printf '%s\n' "$text" | grep -Eq '#[[:space:]]*v[0-9]'; then
            continue
        fi
        fail "$file:$line: the pin of $value has no version comment."
    done < <(grep -nE '^[[:space:]-]*uses:' "$file" || true)
done

if [ "$checked" = 0 ]; then
    fail "The script found no actions in .github/workflows."
fi

if [ "$failed" = 0 ]; then
    echo "All $checked actions are pinned to a full commit SHA, with a version comment."
fi
exit "$failed"
