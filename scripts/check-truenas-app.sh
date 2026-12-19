#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TRAIN="community"
APP="nas-file-indexer"
SOURCE_APP="$ROOT_DIR/packaging/truenas-app/ix-dev/$TRAIN/$APP"
APPS_DIR="${TRUENAS_APPS_DIR:-$HOME/.cache/nas-file-indexer/truenas-apps}"
VALIDATION_IMAGE="${APPS_VALIDATION_IMAGE:-ghcr.io/truenas/apps_validation:slim}"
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
  APPS_VALIDATION_IMAGE     Validation image (default: ghcr.io/truenas/apps_validation:slim)
  APPS_VALIDATION_PLATFORM  Docker platform (default: linux/amd64)

Options:
  --full    Also run the Docker Compose app test for each test_values file
            (requires the docker compose plugin)
  --update  Update the local truenas/apps clone to origin/master before testing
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

if [[ ! -d "$SOURCE_APP" ]]; then
  echo "Draft app directory not found: $SOURCE_APP" >&2
  exit 1
fi

if [[ ! -d "$APPS_DIR/.git" ]]; then
  echo "Cloning truenas/apps into $APPS_DIR"
  mkdir -p "$(dirname "$APPS_DIR")"
  git clone --depth 1 --filter=blob:none --sparse https://github.com/truenas/apps.git "$APPS_DIR"
  git -C "$APPS_DIR" sparse-checkout set .github/scripts .github/workflows ix-dev/community library
elif [[ "$UPDATE" == 1 ]]; then
  echo "Updating truenas/apps in $APPS_DIR"
  git -C "$APPS_DIR" fetch --depth 1 origin master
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

for file in app.yaml item.yaml README.md; do
  if ! diff -u "$SOURCE_APP/$file" "$DEST_APP/$file"; then
    echo "Generated $file differs from packaging/truenas-app draft; update the draft." >&2
    exit 1
  fi
done

docker pull --platform "$PLATFORM" --quiet "$VALIDATION_IMAGE" >/dev/null

if [[ "$FULL" == 1 ]]; then
  if ! docker compose version >/dev/null 2>&1; then
    echo "docker compose plugin is required for --full" >&2
    exit 1
  fi
  shopt -s nullglob
  test_files=("$DEST_APP"/templates/test_values/*.yaml)
  shopt -u nullglob
  if [[ ${#test_files[@]} -eq 0 ]]; then
    echo "No test_values/*.yaml files found" >&2
    exit 1
  fi
  for test_file in "${test_files[@]}"; do
    name="$(basename "$test_file")"
    echo "Running full Docker Compose app test: $name"
    (cd "$APPS_DIR" && python3 .github/scripts/ci.py --train "$TRAIN" --app "$APP" --test-file "$name" --skip-metadata)
  done
else
  shopt -s nullglob
  test_files=("$DEST_APP"/templates/test_values/*.yaml)
  shopt -u nullglob
  if [[ ${#test_files[@]} -eq 0 ]]; then
    echo "No test_values/*.yaml files found" >&2
    exit 1
  fi
  for test_file in "${test_files[@]}"; do
    name="$(basename "$test_file")"
    echo "Rendering validation: $name"
    docker run --rm --platform "$PLATFORM" \
      --user "$(id -u):$(id -g)" \
      -e FAKE_ENV=1 \
      -v "$APPS_DIR:/workspace" \
      --entrypoint /bin/bash \
      "$VALIDATION_IMAGE" \
      -c "cd /workspace && apps_render_app render --path=/workspace/ix-dev/$TRAIN/$APP --values=/workspace/ix-dev/$TRAIN/$APP/templates/test_values/$name"
    docker run --rm --platform "$PLATFORM" \
      -v "$APPS_DIR:/workspace" \
      --entrypoint python3 \
      "$VALIDATION_IMAGE" \
      -c "
import pathlib, tomllib, yaml
rendered = pathlib.Path('/workspace/ix-dev/$TRAIN/$APP/templates/rendered/docker-compose.yaml')
data = yaml.safe_load(rendered.read_text())
assert 'nas-file-indexer' in data.get('services', {}), 'missing nas-file-indexer service'
config = data.get('configs', {}).get('indexer-toml', {}).get('content')
assert config, 'missing generated indexer-toml config'
parsed = tomllib.loads(config)
assert parsed.get('output_dir') == '/out', parsed
assert parsed.get('sources'), parsed
print('Render and TOML validation passed for $name')
"
  done
fi

echo "TrueNAS app draft checks passed"
