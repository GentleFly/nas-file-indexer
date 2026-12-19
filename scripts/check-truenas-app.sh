#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TRAIN="community"
APP="nas-file-indexer"
SOURCE_APP="$ROOT_DIR/packaging/truenas-app/ix-dev/$TRAIN/$APP"
if [[ -n "${TRUENAS_APPS_DIR:-}" ]]; then
  APPS_DIR="$TRUENAS_APPS_DIR"
elif [[ -n "${HOME:-}" ]]; then
  APPS_DIR="$HOME/.cache/nas-file-indexer/truenas-apps"
else
  echo "Set TRUENAS_APPS_DIR or HOME" >&2
  exit 1
fi
APPS_REF="${TRUENAS_APPS_REF:-master}"
VALIDATION_IMAGE="${APPS_VALIDATION_IMAGE:-ghcr.io/truenas/apps_validation@sha256:7e572762185554700b1357250ff2dca995695ac556cc9a82ffbedeb976223c26}"
PLATFORM="${APPS_VALIDATION_PLATFORM:-linux/amd64}"
FULL=0
UPDATE=0

usage() {
  cat <<'EOF'
Usage: scripts/check-truenas-app.sh [--full] [--update]

Checks the TrueNAS Apps draft in packaging/truenas-app against the official
truenas/apps validation tooling.

Environment:
  TRUENAS_APPS_DIR          Clone of https://github.com/truenas/apps
                            (default: ~/.cache/nas-file-indexer/truenas-apps)
  TRUENAS_APPS_REF          Branch/tag/commit to clone/update (default: master)
  APPS_VALIDATION_IMAGE     Validation image (default: digest-pinned official slim image)
  APPS_VALIDATION_PLATFORM  Docker platform (default: linux/amd64)

Options:
  --full    Also run the Docker Compose app test for each test_values file
            (requires the docker compose plugin, jq and openssl)
  --update  Update the local truenas/apps clone to TRUENAS_APPS_REF before testing
EOF
}

for arg in "$@"; do
  case "$arg" in
    --full) FULL=1 ;;
    --update) UPDATE=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

for command in docker git python3; do
  if ! command -v "$command" >/dev/null 2>&1; then
    echo "Missing required command: $command" >&2
    exit 1
  fi
done

if ! python3 -c 'import yaml' >/dev/null 2>&1; then
  echo "Host python3 is missing PyYAML (required by truenas/apps metadata scripts)" >&2
  exit 1
fi

if [[ "$FULL" == 1 ]]; then
  if ! docker compose version >/dev/null 2>&1; then
    echo "docker compose plugin is required for --full" >&2
    exit 1
  fi
  for command in jq openssl; do
    if ! command -v "$command" >/dev/null 2>&1; then
      echo "Missing required command for --full: $command" >&2
      exit 1
    fi
  done
fi

if [[ ! -d "$SOURCE_APP" ]]; then
  echo "Draft app directory not found: $SOURCE_APP" >&2
  exit 1
fi
for generated in "$SOURCE_APP/templates/library" "$SOURCE_APP/templates/rendered"; do
  if [[ -e "$generated" ]]; then
    echo "Draft must not contain generated path: $generated" >&2
    exit 1
  fi
done

if [[ ! -d "$APPS_DIR/.git" ]]; then
  echo "Cloning truenas/apps ($APPS_REF) into $APPS_DIR"
  mkdir -p "$(dirname "$APPS_DIR")"
  git clone --depth 1 --filter=blob:none --sparse --branch "$APPS_REF" \
    https://github.com/truenas/apps.git "$APPS_DIR"
  git -C "$APPS_DIR" sparse-checkout set .github/scripts .github/workflows ix-dev/community library
elif [[ "$UPDATE" == 1 ]]; then
  echo "Updating truenas/apps ($APPS_REF) in $APPS_DIR"
  git -C "$APPS_DIR" fetch --depth 1 origin "$APPS_REF"
  git -C "$APPS_DIR" checkout -f FETCH_HEAD
  git -C "$APPS_DIR" sparse-checkout reapply
fi

DEST_APP="$APPS_DIR/ix-dev/$TRAIN/$APP"
rm -rf "$DEST_APP"
mkdir -p "$(dirname "$DEST_APP")"
cp -a "$SOURCE_APP" "$DEST_APP"

echo "Preparing app libraries"
(cd "$APPS_DIR" && python3 .github/scripts/prepare_libs.py --train "$TRAIN" --app "$APP")

echo "Generating and validating metadata"
(cd "$APPS_DIR" && python3 .github/scripts/generate_metadata.py --train "$TRAIN" --app "$APP" --no-bump)

while IFS= read -r -d '' source_file; do
  rel="${source_file#"$SOURCE_APP"/}"
  if [[ ! -f "$DEST_APP/$rel" ]]; then
    echo "Generated app is missing draft file: $rel" >&2
    exit 1
  fi
  if ! diff -u "$source_file" "$DEST_APP/$rel"; then
    echo "Generated $rel differs from packaging/truenas-app draft; update the draft." >&2
    exit 1
  fi
done < <(find "$SOURCE_APP" -type f -print0)

docker pull --platform "$PLATFORM" --quiet "$VALIDATION_IMAGE" >/dev/null
echo "truenas/apps commit: $(git -C "$APPS_DIR" rev-parse --short=12 HEAD)"
echo "validation image: $(docker image inspect --format '{{index .RepoDigests 0}}' "$VALIDATION_IMAGE" 2>/dev/null || echo "$VALIDATION_IMAGE")"

echo "Running official apps_validation schema checks"
docker run --rm --platform "$PLATFORM" \
  -e FAKE_ENV=1 \
  -e APP_PATH="/workspace/ix-dev/$TRAIN/$APP" \
  -v "$APPS_DIR:/workspace:ro" \
  --entrypoint python3 \
  "$VALIDATION_IMAGE" \
  -c '
import os, sys, types
stub = types.ModuleType("apps_validation.scale_version")
stub.validate_min_max_version_values = lambda *a, **k: None
sys.modules["apps_validation.scale_version"] = stub
from apps_validation.validate_dev_directory import validate_app
validate_app(os.environ["APP_PATH"], "community.nas-file-indexer", "community")
print("Schema validation passed")
'

shopt -s nullglob
test_files=("$DEST_APP"/templates/test_values/*.yaml)
shopt -u nullglob
if [[ ${#test_files[@]} -eq 0 ]]; then
  echo "No test_values/*.yaml files found" >&2
  exit 1
fi

for test_file in "${test_files[@]}"; do
  name="$(basename "$test_file")"
  if [[ ! "$name" =~ ^[A-Za-z0-9._-]+\.yaml$ ]]; then
    echo "Unsupported test_values filename: $name" >&2
    exit 1
  fi
  if [[ "$FULL" == 1 ]]; then
    echo "Running full Docker Compose app test: $name"
    (cd "$APPS_DIR" && python3 .github/scripts/ci.py --train "$TRAIN" --app "$APP" --test-file "$name" --skip-metadata)
    continue
  fi
  echo "Rendering validation: $name"
  docker run --rm --platform "$PLATFORM" \
    --user "$(id -u):$(id -g)" \
    -e FAKE_ENV=1 \
    -e APP_PATH="/workspace/ix-dev/$TRAIN/$APP" \
    -e VALUES_PATH="/workspace/ix-dev/$TRAIN/$APP/templates/test_values/$name" \
    -v "$APPS_DIR:/workspace" \
    --entrypoint /bin/bash \
    "$VALIDATION_IMAGE" \
    -c 'cd /workspace && apps_render_app render --path="$APP_PATH" --values="$VALUES_PATH"'
  docker run --rm --platform "$PLATFORM" \
    -e APP_REL="ix-dev/$TRAIN/$APP" \
    -e TEST_NAME="$name" \
    -v "$APPS_DIR:/workspace:ro" \
    --entrypoint python3 \
    "$VALIDATION_IMAGE" \
    -c '
import os, pathlib, tomllib, yaml
app_rel = os.environ["APP_REL"]
test_name = os.environ["TEST_NAME"]
rendered = pathlib.Path("/workspace") / app_rel / "templates/rendered/docker-compose.yaml"
data = yaml.safe_load(rendered.read_text())
assert "nas-file-indexer" in data.get("services", {}), "missing nas-file-indexer service"
service = data["services"]["nas-file-indexer"]
assert service.get("read_only") is True, "service must be read-only"
config = data.get("configs", {}).get("indexer-toml", {}).get("content")
assert config, "missing generated indexer-toml config"
parsed = tomllib.loads(config)
assert parsed.get("output_dir") == "/out", parsed
assert parsed.get("sources"), parsed
print("Render and TOML validation passed for", test_name)
'
done

echo "TrueNAS app draft checks passed"
