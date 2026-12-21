#!/usr/bin/env bash
# Update the agent from GitHub: git pull, reinstall packages if needed, restart the service. No server reset.
#   bash ~/src/Jobapplier/deploy/update.sh
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
git pull --ff-only
bash deploy/server_setup.sh --update
