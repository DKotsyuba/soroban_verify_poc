#!/usr/bin/env python3
"""
soroban_verify_poc.py

Ultra-minimal Soroban source verification physics demo:
- local target Wasm file
- local source directory
- digest-pinned stellar-cli-docker rebuild
- full byte compare
- fallback compare with contractmetav0 custom section removed

No API, no DB, no queue, no Rust helper, no Stellar-RPC fetching.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable

CONTRACT_META_SECTION = "contractmetav0"
HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
EXCLUDED_SOURCE_DIRS = {".git", "target"}


class WasmParseError(Exception):
    pass


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_cmd(cmd: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "command failed with exit code "
            f"{proc.returncode}\ncmd: {cmd!r}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def require_digest_pinned_image(image: str) -> None:
    if "@sha256:" not in image:
        raise ValueError(
            "--image must be digest-pinned, e.g. "
            "docker.io/stellar/stellar-cli:27.0.0@sha256:<single-arch-digest>"
        )


def validate_manifest_path(value: str) -> str:
    p = Path(value)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError("--manifest-path must be relative to /source and must not contain '..'")
    return p.as_posix()


def demo_source_sha256(source_dir: Path) -> str:
    """
    Deterministic demo source-tree hash.

    This is good enough to populate `--meta source_sha256` for a local demo.
    It is NOT a production SEP-58 source package canonicalization rule.
    Production should hash the exact submitted source artifact.
    """
    root = source_dir.resolve()
    h = hashlib.sha256()
    h.update(b"SOROBAN-VERIFY-POC-SOURCE-TREE-V1\0")

    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root)
        if any(part in EXCLUDED_SOURCE_DIRS for part in rel.parts):
            continue
        if not path.is_file():
            continue
        rel_bytes = rel.as_posix().encode("utf-8")
        content = path.read_bytes()
        h.update(b"file\0")
        h.update(rel_bytes)
        h.update(b"\0")
        h.update(str(len(content)).encode("ascii"))
        h.update(b"\0")
        h.update(content)
        h.update(b"\0")

    return h.hexdigest()


def resolve_rustup_toolchain(image: str, platform: str, timeout: int) -> str:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--platform",
        platform,
        "--entrypoint",
        "rustup",
        image,
        "default",
    ]
    proc = run_cmd(cmd, timeout=timeout)
    out = proc.stdout.strip()
    if not out:
        raise RuntimeError("rustup default returned empty output")
    return out.split()[0]


def build_docker_command(
    *,
    image: str,
    platform: str,
    source_dir: Path,
    manifest_path: str,
    source_sha256: str,
    rustup_toolchain: str,
    source_uri: str | None,
    cpus: str,
    memory: str,
) -> list[str]:
    cmd = [
        "docker",
        "run",
        "--rm",
        "--platform",
        platform,
        # Minimal sane demo guardrails. Not production hardening.
        "--cap-drop=ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        "512",
        "--cpus",
        cpus,
        "--memory",
        memory,
        "-v",
        f"{source_dir.resolve()}:/source",
        "-e",
        f"RUSTUP_TOOLCHAIN={rustup_toolchain}",
        image,
        "contract",
        "build",
        f"--manifest-path={manifest_path}",
        "--locked",
        "--optimize",
        "--meta",
        f"bldimg={image}",
        "--meta",
        "bldopt=--optimize",
        "--meta",
        f"source_sha256={source_sha256}",
    ]
    if source_uri:
        cmd.extend(["--meta", f"source_uri={source_uri}"])
    return cmd


def locate_rebuilt_wasm(source_dir: Path, explicit_path: str | None, started_at: float) -> Path:
    if explicit_path:
        p = Path(explicit_path)
        if not p.is_absolute():
            p = source_dir / p
        if not p.exists():
            raise FileNotFoundError(f"explicit rebuilt Wasm path does not exist: {p}")
        return p

    target_dir = source_dir / "target"
    if not target_dir.exists():
        raise FileNotFoundError(f"no target directory found after build: {target_dir}")

    candidates: list[tuple[float, Path]] = []
    for p in target_dir.rglob("*.wasm"):
        try:
            candidates.append((p.stat().st_mtime, p))
        except OSError:
            continue

    if not candidates:
        raise FileNotFoundError(f"no .wasm files found under {target_dir}")

    # Prefer files touched by this build, but fall back to newest file for demo convenience.
    fresh = [(mtime, p) for (mtime, p) in candidates if mtime >= started_at - 2]
    pool = fresh or candidates

    # If the CLI emits an optimized file name, prefer it.
    optimized = [item for item in pool if ".optimized" in item[1].name]
    pool = optimized or pool

    pool.sort(key=lambda item: item[0], reverse=True)
    return pool[0][1]


def read_uleb_u32(data: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    for _ in range(5):
        if pos >= len(data):
            raise WasmParseError("unexpected EOF while reading u32 LEB128")
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return result, pos
        shift += 7
    raise WasmParseError("u32 LEB128 is too long")


def strip_custom_section(data: bytes, name_to_strip: str) -> tuple[bytes, int]:
    """
    Remove all custom sections named `name_to_strip`.

    This is a minimal Wasm section walker:
    - validates only magic/version and section framing
    - understands custom-section names
    - preserves all non-stripped bytes exactly as they appeared
    """
    if len(data) < 8 or data[:4] != b"\x00asm" or data[4:8] != b"\x01\x00\x00\x00":
        raise WasmParseError("not a supported Wasm v1 binary")

    out = bytearray(data[:8])
    pos = 8
    removed = 0

    while pos < len(data):
        section_start = pos
        section_id = data[pos]
        pos += 1
        payload_size, pos = read_uleb_u32(data, pos)
        payload_start = pos
        payload_end = payload_start + payload_size
        if payload_end > len(data):
            raise WasmParseError("section payload extends past EOF")

        remove = False
        if section_id == 0:  # custom section
            try:
                name_len, name_pos = read_uleb_u32(data, payload_start)
                name_end = name_pos + name_len
                if name_end <= payload_end:
                    section_name = data[name_pos:name_end].decode("utf-8", "strict")
                    remove = section_name == name_to_strip
            except Exception:
                # Keep malformed custom sections; full parser is out of PoC scope.
                remove = False

        if remove:
            removed += 1
        else:
            out.extend(data[section_start:payload_end])

        pos = payload_end

    return bytes(out), removed


def compare_wasm(target_bytes: bytes, rebuilt_bytes: bytes) -> dict[str, object]:
    target_hash = sha256_hex(target_bytes)
    rebuilt_hash = sha256_hex(rebuilt_bytes)

    result: dict[str, object] = {
        "target_sha256": target_hash,
        "rebuilt_sha256": rebuilt_hash,
    }

    if target_bytes == rebuilt_bytes:
        result.update(
            {
                "verdict": "exact",
                "target_contractmetav0_sections_removed": 0,
                "rebuilt_contractmetav0_sections_removed": 0,
            }
        )
        return result

    try:
        target_norm, target_removed = strip_custom_section(target_bytes, CONTRACT_META_SECTION)
        rebuilt_norm, rebuilt_removed = strip_custom_section(rebuilt_bytes, CONTRACT_META_SECTION)
    except WasmParseError as exc:
        result.update({"verdict": "mismatch", "normalization_error": str(exc)})
        return result

    result.update(
        {
            "normalized_target_sha256": sha256_hex(target_norm),
            "normalized_rebuilt_sha256": sha256_hex(rebuilt_norm),
            "target_contractmetav0_sections_removed": target_removed,
            "rebuilt_contractmetav0_sections_removed": rebuilt_removed,
        }
    )

    if target_norm == rebuilt_norm and (target_removed > 0 or rebuilt_removed > 0):
        result["verdict"] = "code_match_meta_diff"
    else:
        result["verdict"] = "mismatch"
    return result


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ultra-minimal Soroban Wasm/source verification PoC"
    )
    parser.add_argument("--target-wasm", required=True, type=Path, help="local target Wasm file")
    parser.add_argument("--source-dir", required=True, type=Path, help="local source directory mounted as /source")
    parser.add_argument(
        "--manifest-path",
        required=True,
        help="Cargo.toml path relative to source dir, e.g. contracts/foo/Cargo.toml",
    )
    parser.add_argument(
        "--image",
        required=True,
        help="digest-pinned stellar-cli Docker image, e.g. docker.io/stellar/stellar-cli:27.0.0@sha256:...",
    )
    parser.add_argument("--platform", default="linux/amd64", help="Docker platform; default: linux/amd64")
    parser.add_argument(
        "--source-sha256",
        help="64-hex source artifact hash for metadata; if omitted, uses demo source-tree hash",
    )
    parser.add_argument("--source-uri", help="optional source_uri metadata value")
    parser.add_argument(
        "--rebuilt-wasm",
        help="optional rebuilt Wasm path after build; relative to source-dir or absolute",
    )
    parser.add_argument("--timeout", type=int, default=900, help="timeout per Docker command in seconds")
    parser.add_argument("--cpus", default="2", help="Docker CPU limit for build container")
    parser.add_argument("--memory", default="4g", help="Docker memory limit for build container")
    return parser.parse_args(list(argv))


def main(argv: Iterable[str] = sys.argv[1:]) -> int:
    try:
        args = parse_args(argv)

        if shutil.which("docker") is None:
            raise RuntimeError("docker CLI not found on PATH")

        target_wasm = args.target_wasm.resolve()
        source_dir = args.source_dir.resolve()
        if not target_wasm.is_file():
            raise FileNotFoundError(f"target Wasm not found: {target_wasm}")
        if not source_dir.is_dir():
            raise FileNotFoundError(f"source dir not found: {source_dir}")

        image = args.image
        require_digest_pinned_image(image)
        manifest_path = validate_manifest_path(args.manifest_path)

        source_sha256 = args.source_sha256 or demo_source_sha256(source_dir)
        if not HEX64.match(source_sha256):
            raise ValueError("source_sha256 must be 64 hex characters")

        target_bytes = target_wasm.read_bytes()

        rustup_toolchain = resolve_rustup_toolchain(image, args.platform, args.timeout)

        started_at = time.time()
        docker_cmd = build_docker_command(
            image=image,
            platform=args.platform,
            source_dir=source_dir,
            manifest_path=manifest_path,
            source_sha256=source_sha256,
            rustup_toolchain=rustup_toolchain,
            source_uri=args.source_uri,
            cpus=args.cpus,
            memory=args.memory,
        )
        run_cmd(docker_cmd, timeout=args.timeout)

        rebuilt_path = locate_rebuilt_wasm(source_dir, args.rebuilt_wasm, started_at)
        rebuilt_bytes = rebuilt_path.read_bytes()
        comparison = compare_wasm(target_bytes, rebuilt_bytes)

        output = {
            "verdict": comparison.pop("verdict"),
            "target_wasm": str(target_wasm),
            "rebuilt_wasm": str(rebuilt_path),
            "image": image,
            "platform": args.platform,
            "rustup_toolchain": rustup_toolchain,
            "manifest_path": manifest_path,
            "source_sha256_used_for_meta": source_sha256,
            "docker_command": docker_cmd,
            **comparison,
        }
        print(json.dumps(output, indent=2, sort_keys=True))
        return 0 if output["verdict"] in {"exact", "code_match_meta_diff"} else 1

    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
