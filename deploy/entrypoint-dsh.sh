#!/bin/sh
set -eu
exec python -m apps.aiops_dsh_runtime "$@"
