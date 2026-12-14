#!/bin/bash
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
[[ $(git rev-parse --is-shallow-repository) = false ]] || { echo 'Historique incomplet.' >&2; exit 1; }
gitleaks git --log-opts='--all --full-history' --redact=100 --no-banner .
gitleaks git --pre-commit --staged --redact=100 --no-banner
git ls-files -ci --exclude-standard | grep -q . && { echo 'Fichiers ignorés suivis par Git.' >&2; exit 1; }
exit 0
