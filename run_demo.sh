#!/usr/bin/env bash
# Run the full Soroban Verify PoC demo from a fresh public source checkout.
#
# This intentionally has no dependencies beyond Docker, Python 3.11+, and git.
# It auto-selects a digest-pinned stellar-cli image for the host architecture.
# To refresh the single-architecture digests in the future, if Docker buildx is
# installed, inspect the multi-arch tag with:
#   docker buildx imagetools inspect docker.io/stellar/stellar-cli:27.0.0

set -euo pipefail

SOROBAN_EXAMPLES_URL="https://github.com/stellar/soroban-examples.git"
MANIFEST_PATH="hello_world/Cargo.toml"
REBUILT_WASM_REL="hello_world/target/wasm32v1-none/release/soroban_hello_world_contract.wasm"
META_DIFF_SHA="1111111111111111111111111111111111111111111111111111111111111111"

ARM64_IMAGE="docker.io/stellar/stellar-cli:27.0.0@sha256:80a667750133b88ed1a07c82ab80c5863db8f83145c4d98ac741b3e5c7b10841"
AMD64_IMAGE="docker.io/stellar/stellar-cli:27.0.0@sha256:a63366ef5fcd709759994f9f9109b68144f7158abd68e97421357fa8932df78d"

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VERIFIER="$SCRIPT_DIR/soroban_verify_poc.py"

WORK_DIR=""
PYTHON_BIN=""
LAST_VERDICT=""

print_header() {
  cat <<'EOF'
Soroban Verify PoC demo
=======================
This will:
  1. Check for Docker, Python 3.11+, and git.
  2. Clone the public stellar/soroban-examples repository into a temp directory.
  3. Build a fresh hello_world Wasm fixture with the local verifier script.
  4. Run three cases: exact, metadata-only difference, and mismatch.
EOF
}

die() {
  printf '\nERROR: %s\n' "$*" >&2
  exit 1
}

cleanup() {
  if [ -z "$WORK_DIR" ]; then
    return
  fi

  if [ "${KEEP:-0}" = "1" ]; then
    printf '\nKEEP=1 set; leaving demo work directory at: %s\n' "$WORK_DIR"
  else
    rm -rf "$WORK_DIR"
  fi
}

preflight() {
  if ! command -v docker >/dev/null 2>&1; then
    die "Docker CLI not found. Install Docker Desktop or Docker Engine, then try again."
  fi

  if ! docker info >/dev/null 2>&1; then
    die "Docker daemon is not running or not reachable. Start Docker, then try again."
  fi

  if ! command -v python3 >/dev/null 2>&1; then
    die "python3 not found. Install Python 3.11 or newer, then try again."
  fi
  PYTHON_BIN="$(command -v python3)"

  if ! "$PYTHON_BIN" - <<'PY' >/dev/null 2>&1
import sys
raise SystemExit(0 if sys.version_info >= (3, 11) else 1)
PY
  then
    die "Python 3.11 or newer is required. Install/update Python, then try again."
  fi

  if ! command -v git >/dev/null 2>&1; then
    die "git not found. Install git, then try again."
  fi

  if [ ! -f "$VERIFIER" ]; then
    die "Verifier script not found next to run_demo.sh: $VERIFIER"
  fi
}

detect_image_and_platform() {
  local arch="${1}"
  local default_image=""
  local default_platform=""

  case "$arch" in
    arm64|aarch64)
      default_image="$ARM64_IMAGE"
      default_platform="linux/arm64"
      ;;
    x86_64|amd64)
      default_image="$AMD64_IMAGE"
      default_platform="linux/amd64"
      ;;
    *)
      if [ -z "${IMAGE:-}" ] || [ -z "${PLATFORM:-}" ]; then
        die "Unsupported host architecture '$arch'. Set both IMAGE and PLATFORM, then rerun."
      fi
      ;;
  esac

  IMAGE="${IMAGE:-$default_image}"
  PLATFORM="${PLATFORM:-$default_platform}"

  case "$IMAGE" in
    *@sha256:*) ;;
    *) die "IMAGE must be digest-pinned and contain @sha256:. Current IMAGE: $IMAGE" ;;
  esac

  printf '\nUsing Docker image: %s\n' "$IMAGE"
  printf 'Using Docker platform: %s\n' "$PLATFORM"
}

json_get() {
  local field="$1"
  "$PYTHON_BIN" -c 'import json, sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$field"
}

run_verifier_case() {
  local label="$1"
  local expected="$2"
  shift 2

  printf '\n--- %s ---\n' "$label"
  printf 'Expected verdict: "%s"\n' "$expected"

  local output=""
  local status=0
  set +e
  output="$($PYTHON_BIN "$VERIFIER" "$@" 2>&1)"
  status=$?
  set -e

  local log_path="$WORK_DIR/${label}.json"
  printf '%s\n' "$output" > "$log_path"

  local verdict=""
  verdict="$(printf '%s\n' "$output" | json_get verdict 2>/dev/null || true)"
  if [ -z "$verdict" ]; then
    printf '%s\n' "$output" >&2
    die "$label did not produce a parseable JSON verdict. Exit status: $status"
  fi

  printf 'Verifier exit status: %s\n' "$status"
  printf 'Verifier verdict: "%s"\n' "$verdict"
  printf 'Full verifier JSON: %s\n' "$log_path"

  LAST_VERDICT="$verdict"
}

seed_target_fixture() {
  local examples_dir="$1"
  local target_wasm="$2"
  local bootstrap_target="$WORK_DIR/bootstrap-placeholder.wasm"
  local rebuilt_wasm="$examples_dir/$REBUILT_WASM_REL"

  printf '\nBuilding fresh hello_world target fixture...\n'

  # The verifier requires an existing target Wasm to compare against. For the
  # fixture seed only, use a tiny valid Wasm placeholder; the expected mismatch
  # is ignored after the verifier has rebuilt the real hello_world artifact with
  # the same metadata path used by normal verification runs.
  "$PYTHON_BIN" - <<'PY' "$bootstrap_target"
from pathlib import Path
import sys
Path(sys.argv[1]).write_bytes(b"\0asm\x01\0\0\0")
PY

  local output=""
  local status=0
  set +e
  output="$($PYTHON_BIN "$VERIFIER" \
    --target-wasm "$bootstrap_target" \
    --source-dir "$examples_dir" \
    --manifest-path "$MANIFEST_PATH" \
    --image "$IMAGE" \
    --platform "$PLATFORM" \
    --rebuilt-wasm "$REBUILT_WASM_REL" 2>&1)"
  status=$?
  set -e

  printf '%s\n' "$output" > "$WORK_DIR/fixture-seed.json"

  if [ "$status" -eq 2 ]; then
    printf '%s\n' "$output" >&2
    die "Fixture build failed."
  fi

  if [ ! -s "$rebuilt_wasm" ]; then
    printf '%s\n' "$output" >&2
    die "Fixture build did not produce expected Wasm: $rebuilt_wasm"
  fi

  local seed_verdict=""
  seed_verdict="$(printf '%s\n' "$output" | json_get verdict 2>/dev/null || true)"
  local seed_source_sha=""
  seed_source_sha="$(printf '%s\n' "$output" | json_get source_sha256_used_for_meta 2>/dev/null || true)"
  if [ -z "$seed_source_sha" ]; then
    printf '%s\n' "$output" >&2
    die "Could not read source_sha256_used_for_meta from fixture seed output."
  fi

  cp "$rebuilt_wasm" "$target_wasm"
  FIXTURE_SOURCE_SHA="$seed_source_sha"

  printf 'Fixture seed verdict against placeholder: "%s" (expected during seeding)\n' "${seed_verdict:-unknown}"
  printf 'Fixture source_sha256 metadata: %s\n' "$FIXTURE_SOURCE_SHA"
  printf 'Target fixture: %s\n' "$target_wasm"
}

mutate_hello_world_source() {
  local examples_dir="$1"
  "$PYTHON_BIN" - <<'PY' "$examples_dir/hello_world/src/lib.rs"
from pathlib import Path
import sys

path = Path(sys.argv[1])
text = path.read_text()
replacements = [
    ('String::from_str(&env, "Hello")', 'String::from_str(&env, "Hello from demo")'),
    ('"Hello"', '"Hello from demo"'),
]
for old, new in replacements:
    if old in text:
        path.write_text(text.replace(old, new, 1))
        break
else:
    raise SystemExit(f"could not find hello_world greeting string in {path}")
PY
}

main() {
  print_header
  preflight
  detect_image_and_platform "$(uname -m)"

  WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/soroban-verify-demo.XXXXXX")"
  trap cleanup EXIT

  local examples_dir="$WORK_DIR/soroban-examples"
  local fixtures_dir="$WORK_DIR/fixtures"
  local target_wasm="$fixtures_dir/hello_world.target.wasm"
  mkdir -p "$fixtures_dir"

  printf '\nDemo work directory: %s\n' "$WORK_DIR"

  if [ -d "$examples_dir/.git" ]; then
    printf 'Using existing checkout: %s\n' "$examples_dir"
  else
    printf 'Cloning public examples: %s\n' "$SOROBAN_EXAMPLES_URL"
    git clone --depth 1 "$SOROBAN_EXAMPLES_URL" "$examples_dir"
  fi

  seed_target_fixture "$examples_dir" "$target_wasm"

  run_verifier_case "EXACT" "exact" \
    --target-wasm "$target_wasm" \
    --source-dir "$examples_dir" \
    --manifest-path "$MANIFEST_PATH" \
    --image "$IMAGE" \
    --platform "$PLATFORM" \
    --source-sha256 "$FIXTURE_SOURCE_SHA" \
    --rebuilt-wasm "$REBUILT_WASM_REL"
  local exact_verdict="$LAST_VERDICT"

  run_verifier_case "CODE_MATCH_META_DIFF" "code_match_meta_diff" \
    --target-wasm "$target_wasm" \
    --source-dir "$examples_dir" \
    --manifest-path "$MANIFEST_PATH" \
    --image "$IMAGE" \
    --platform "$PLATFORM" \
    --source-sha256 "$META_DIFF_SHA" \
    --rebuilt-wasm "$REBUILT_WASM_REL"
  local meta_verdict="$LAST_VERDICT"

  mutate_hello_world_source "$examples_dir"
  run_verifier_case "MISMATCH" "mismatch" \
    --target-wasm "$target_wasm" \
    --source-dir "$examples_dir" \
    --manifest-path "$MANIFEST_PATH" \
    --image "$IMAGE" \
    --platform "$PLATFORM" \
    --source-sha256 "$FIXTURE_SOURCE_SHA" \
    --rebuilt-wasm "$REBUILT_WASM_REL"
  local mismatch_verdict="$LAST_VERDICT"
  git -C "$examples_dir" checkout -- hello_world/src/lib.rs

  printf '\nSummary\n'
  printf '=======\n'
  printf 'EXACT:                %s\n' "$exact_verdict"
  printf 'CODE_MATCH_META_DIFF: %s\n' "$meta_verdict"
  printf 'MISMATCH:             %s\n' "$mismatch_verdict"

  if [ "$exact_verdict" = "exact" ] && \
     [ "$meta_verdict" = "code_match_meta_diff" ] && \
     [ "$mismatch_verdict" = "mismatch" ]; then
    printf '\nDEMO PASSED\n'
  else
    printf '\nDEMO FAILED\n' >&2
    [ "$exact_verdict" = "exact" ] || printf 'Expected EXACT to be exact, got %s\n' "$exact_verdict" >&2
    [ "$meta_verdict" = "code_match_meta_diff" ] || printf 'Expected CODE_MATCH_META_DIFF to be code_match_meta_diff, got %s\n' "$meta_verdict" >&2
    [ "$mismatch_verdict" = "mismatch" ] || printf 'Expected MISMATCH to be mismatch, got %s\n' "$mismatch_verdict" >&2
    exit 1
  fi
}

main "$@"
