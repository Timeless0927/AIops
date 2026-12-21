#!/bin/sh
# Only the task-owned container/volume; does not stop Lima or other services.
set -eu
dsh_task_container=/tmp/aiops-dsh-local-validation-env/container
dsh_task_image=aiops-dsh-runtime:integration-v2
dsh_task_digest=sha256:7dfa8dda4a1bb8932ac4a0d679729b3ae01d1b7b98a81f2b708a1b73e232084d
case "${2:-builtin}" in
  builtin) dsh_task_name=aiops-dsh-integration; dsh_task_volume=aiops-dsh-integration-data ;;
  plugin) dsh_task_name=aiops-dsh-plugin; dsh_task_volume=aiops-dsh-plugin-data ;;
  *) echo 'role must be builtin or plugin' >&2; exit 2 ;;
esac
case "${1:-}" in
  start|prepare)
    dsh_local_digests=$("$dsh_task_container" image inspect "$dsh_task_image" --format '{{json .RepoDigests}}')
    case "$dsh_local_digests" in
      *"@$dsh_task_digest"*) ;;
      *) echo 'Task image digest differs from the accepted build' >&2; exit 1 ;;
    esac
    ;;
esac
case "${1:-}" in
  prepare)
    [ "$dsh_task_name" = aiops-dsh-integration ] || { echo 'Use trusted installed-profile preparation for nonempty plugins' >&2; exit 2; }
    "$dsh_task_container" run --pull never --rm --network none --read-only --cap-drop ALL \
      --security-opt no-new-privileges --tmpfs /tmp:rw,exec,size=268435456,mode=1777 \
      -v aiops-dsh-integration-data:/data \
      -v /workspace/runtime-integration/public:/public:ro \
      --entrypoint python "$dsh_task_image" \
      -m apps.aiops_dsh_runtime.profile --home /data/dsh \
      --admission-snapshot /public/empty-snapshot.json \
      --evidence /data/profile-evidence.json --gateway-manifest /data/gateway-profile.json
    ;;
  start)
    "$dsh_task_container" run --pull never -d --name "$dsh_task_name" --network none \
      --read-only --cap-drop ALL --security-opt no-new-privileges --cpus 1 --memory 1g \
      --pids-limit 128 --tmpfs /tmp:rw,exec,nosuid,size=268435456,mode=1777 \
      -e PYTHONPATH=/app -e AIOPS_GATEWAY_TOKEN=synthetic-must-not-inherit \
      -e KUBECONFIG=synthetic-must-not-inherit -e CONNECTOR_TOKEN=synthetic-must-not-inherit \
      -e HTTP_PROXY=http://synthetic-must-not-inherit.invalid -e AWS_SECRET_ACCESS_KEY=synthetic-must-not-inherit \
      -v "$dsh_task_volume:/data" -v /workspace/runtime-integration/public:/public:ro \
      -v /workspace/runtime-integration/fixture:/fixture:ro \
      --entrypoint python "$dsh_task_image" /fixture/local_fixture.py
    ;;
  restart)
    "$dsh_task_container" restart "$dsh_task_name"
    ;;
  status)
    "$dsh_task_container" ps -a --filter "name=$dsh_task_name"
    ;;
  *) echo 'usage: local-container.sh prepare|start|restart|status [builtin|plugin]' >&2; exit 2 ;;
esac
