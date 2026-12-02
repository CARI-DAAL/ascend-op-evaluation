#!/usr/bin/env bash
# Start the ascend-op-eval service on A5-29 (Atlas 950PR, x86_64, driver
# 25.7.rc1.b999) using the thin overlay built on cann92-base:20261116.
#
# Usage:
#   ASCEND_OP_EVAL_CARDS=6,7 ./deploy-950pr/run-ascend-op-eval-950pr.sh
#
# Requires: image built with
#   docker build -f deploy-950pr/Dockerfile.950pr -t ascend-op-eval:950pr-local .
#
# The host only supplies driver/firmware/hccn/dcmi/npu-smi; CANN 9.2.0 and the
# torch 2.10 / torch_npu 2.10 / triton-ascend 3.6 stack come from the image.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${ASCEND_OP_EVAL_IMAGE:-ascend-op-eval:950pr-local}"
PY=/root/miniconda3/envs/py311/bin/python3.11
CONTAINER="${ASCEND_OP_EVAL_CONTAINER:-ascend-op-eval-950}"
REDIS_CONTAINER=ascend-op-eval-redis
# Locally loaded tag for the pinned image
# redis:7.4.10-alpine3.21@sha256:e7723ff73d963f5cc6d9c4643ea3d989527a402a319239054e9472a7fb9219a2
# (fetched with deploy-950pr/fetch_redis_image.py because the daemon cannot pull).
REDIS_IMAGE=ascend-op-eval-redis:7.4.10

# cann92-base:20261116 ships the opp without tbe/kernel, so every aclnn op fails
# (EZ1013) and the card canary never passes. Mount the same-build kernels read-only.
# Set ASCEND_OP_EVAL_OPP_KERNEL_DIR= (empty) to start without the mount.
OPP_KERNEL_DIR="${ASCEND_OP_EVAL_OPP_KERNEL_DIR-/data/yzc/cann-9.2.0/cann-9.2.0/opp/built-in/op_impl/ai_core/tbe/kernel}"
kernel_mount=()
if [[ -n "$OPP_KERNEL_DIR" ]]; then
  [[ -d "$OPP_KERNEL_DIR" ]] || { echo "opp kernel dir not found: $OPP_KERNEL_DIR" >&2; exit 2; }
  kernel_mount=(-v "$OPP_KERNEL_DIR:/usr/local/Ascend/cann-9.2.0/opp/built-in/op_impl/ai_core/tbe/kernel:ro")
fi

CARDS="${ASCEND_OP_EVAL_CARDS:-6,7}"
API_HOST="${ASCEND_OP_EVAL_API_HOST:-$(hostname -I | awk '{print $1}')}"
[[ -n "$API_HOST" && "$API_HOST" != "0.0.0.0" ]] || { echo "set ASCEND_OP_EVAL_API_HOST to a private IPv4" >&2; exit 2; }

cd "$REPO"
SHA="$(git rev-parse HEAD)"
echo "repo=$REPO image=$IMAGE sha=$SHA api=$API_HOST cards=$CARDS"

# --- caller capability secret (static bearer-token registry, mode 0600) ---
mkdir -p .secrets deploy-950pr logs
if [[ ! -f .secrets/caller-token.json ]]; then
  TOKEN="$(openssl rand -hex 32)"
  printf '{"capabilities":[{"token":"%s","caller_id":"a5-29-admin","caller_class":"trusted","scopes":["grade:submit","grade:read","observer:read"]}]}\n' \
    "$TOKEN" > .secrets/caller-token.json
  printf '%s' "$TOKEN" > .secrets/token.txt
  chmod 600 .secrets/caller-token.json .secrets/token.txt
  echo "generated .secrets/caller-token.json (client token in .secrets/token.txt)"
fi

# --- release manifest bound to the reviewed source build ---
BOUND=deploy-950pr/release-manifest-bound.json
if [[ ! -f "$BOUND" ]] || ! grep -q "$SHA" "$BOUND"; then
  echo "generating release manifest for $SHA"
  # The overlay image has the real service deps (rfc8785); the repo provides scripts/.
  # It inherits ENTRYPOINT /bin/bash from cann92-base, so bypass it for the generator.
  docker run --rm -v "$REPO":/src -w /src --entrypoint "$PY" "$IMAGE" scripts/release_manifest.py \
    generate --output deploy-950pr/release-manifest.json --source-revision "$SHA"
  docker run --rm -v "$REPO":/src -w /src --entrypoint "$PY" "$IMAGE" scripts/release_manifest.py \
    bind --manifest deploy-950pr/release-manifest.json --output "$BOUND" --build "git:$SHA"
fi

# --- managed local Redis with AOF (durable accepted evaluations) ---
if ! docker ps --format '{{.Names}}' | grep -qx "$REDIS_CONTAINER"; then
  if ! docker image inspect "$REDIS_IMAGE" >/dev/null 2>&1; then
    echo "Redis image $REDIS_IMAGE missing; load it first:" >&2
    echo "  docker run --rm -e https_proxy=\$PIP_PROXY -v \"\$REPO\":/src -v /tmp:/out cann92-base:20261116 python3 /src/deploy-950pr/fetch_redis_image.py --output /out/redis-7.4.10.image.tar && docker load -i /tmp/redis-7.4.10.image.tar" >&2
    exit 2
  fi
  if ss -ltn | grep -q ':6379 '; then
    echo "port 6379 already in use; refusing to start a second Redis" >&2
    exit 2
  fi
  docker run -d --name "$REDIS_CONTAINER" --network host --restart unless-stopped \
    -v triton-eval-redis-v2:/data "$REDIS_IMAGE" \
    redis-server --bind 127.0.0.1 --port 6379 --save "" \
      --appendonly yes --appendfsync always --aof-use-rdb-preamble yes
fi

# --- service: API + CPU worker + one NPU worker per card ---
docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
docker run -d --name "$CONTAINER" \
  --network host --ipc shareable --privileged --shm-size 32g \
  --restart unless-stopped \
  -e PYTHON_BIN="$PY" -e HOME=/tmp \
  -e ASCEND_OP_EVAL_REDIS_URL=redis://127.0.0.1:6379/7 \
  -e ASCEND_OP_EVAL_REDIS_PREFIX=triton-eval:v2.1 \
  -e ASCEND_OP_EVAL_API_HOST="$API_HOST" \
  -e ASCEND_OP_EVAL_API_PORT=11907 \
  -e ASCEND_OP_EVAL_CARDS="$CARDS" \
  -e ASCEND_OP_EVAL_CPU_WORKERS="${ASCEND_OP_EVAL_CPU_WORKERS:-1}" \
  -e ASCEND_OP_EVAL_DEVICE_HOLD_MB="${ASCEND_OP_EVAL_DEVICE_HOLD_MB:-64}" \
  -e ASCEND_OP_EVAL_EVALUATOR_BUILD="git:$SHA" \
  -e ASCEND_OP_EVAL_RELEASE_MODE=release \
  -e ASCEND_OP_EVAL_RELEASE_MANIFEST=/opt/ascend-op-eval/deploy-950pr/release-manifest-bound.json \
  -e ASCEND_OP_EVAL_CAPABILITY_SECRET_PATH=/run/secrets/ascend-op-eval \
  -e ASCEND_OP_EVAL_CANN_FINGERPRINT="${ASCEND_OP_EVAL_CANN_FINGERPRINT:-cann-9.2.0_20261015}" \
  -e ASCEND_OP_EVAL_WORKER_HARDWARE_MODEL=Ascend950PR \
  -e ASCEND_OP_EVAL_WORKER_DRIVER_VERSION=25.7.rc1.b999 \
  -e ASCEND_OP_EVAL_WORKER_RUNTIME_VERSION=CANN-9.2.0 \
  -e ASCEND_OP_EVAL_WORKER_TOOLCHAIN_VERSION='CANN 9.2.0 / python 3.11 / torch 2.10.0+cpu / torch_npu 2.10.0.post7 / triton_ascend 3.6.0+dev20261010' \
  -e CANN_SET_ENV_PATH=/usr/local/Ascend/ascend-toolkit/set_env.sh \
  -e ASCEND_DRIVER_PATH=/usr/local/Ascend/driver \
  -v /usr/local/Ascend/driver:/usr/local/Ascend/driver \
  -v /usr/local/Ascend/firmware:/usr/local/Ascend/firmware \
  -v /etc/hccn.conf:/etc/hccn.conf:ro \
  -v /usr/local/dcmi:/usr/local/dcmi \
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \
  -v /etc/ascend_install.info:/etc/ascend_install.info \
  -v "$REPO/logs":/opt/ascend-op-eval/logs \
  -v "$REPO/deploy-950pr/release-manifest-bound.json":/opt/ascend-op-eval/deploy-950pr/release-manifest-bound.json:ro \
  -v "$REPO/.secrets/caller-token.json":/run/secrets/ascend-op-eval:ro \
  ${kernel_mount[@]+"${kernel_mount[@]}"} \
  --entrypoint /usr/local/bin/entrypoint.sh \
  "$IMAGE" all

echo "deployed $CONTAINER on cards=$CARDS api=http://$API_HOST:11907"
echo "logs:   docker logs -f $CONTAINER"
echo "token:  $REPO/.secrets/token.txt"
