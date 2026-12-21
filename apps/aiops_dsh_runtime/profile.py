"""SHA-256 evidence for the exact trusted deployment profile, not approval policy."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import re
from urllib.parse import urlsplit

import yaml

from aiops.contracts.dsh import canonical_json
from .sdk_adapter import DSH_RELEASE


MODULE_ROOT = Path(__file__).resolve().parent


def _source_spec(item):
    source, name, version = item["source"], item["name"], item["version"]
    if not re.fullmatch(r"(?:@[a-z0-9._-]+/)?[a-z0-9._-]+", name):
        raise ValueError("Invalid admitted package name")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version):
        raise ValueError("Admitted package version must be exact")
    if source["type"] == "npm" and not set(source) - {"type", "registry"}:
        registry = source.get("registry", "https://registry.npmjs.org").rstrip("/")
        parsed = urlsplit(registry)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Invalid admitted registry")
        return version, registry
    if source["type"] == "git" and not set(source) - {"type", "url", "commit", "path"}:
        parsed = urlsplit(source["url"])
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Invalid admitted Git source")
        if not re.fullmatch(r"[0-9a-f]{40}", source["commit"]):
            raise ValueError("Admitted Git commit must be exact")
        suffix = ""
        if "path" in source:
            if not re.fullmatch(r"[A-Za-z0-9._/-]+", source["path"]) or any(
                    part in {"", ".", ".."} for part in source["path"].split("/")):
                raise ValueError("Invalid admitted Git path")
            suffix = "&path:" + source["path"]
        return "git+" + source["url"] + "#" + source["commit"] + suffix, None
    raise ValueError("Unsupported admitted source")


def validate_installed_plugins(profile: Path, package: dict, plugins: list):
    """Bind approval to native importer, resolution and installed package metadata.

    Unrecognized native lock shapes fail closed; a self-consistent digest alone
    cannot prove that a different source/version is the admitted one.
    """
    names = [item["name"] for item in plugins]
    if len(names) != len(set(names)):
        raise ValueError("Conflicting admitted package names")
    if set(package.get("dependencies", {})) != set(names):
        raise ValueError("Native dependencies differ from admitted plugins")
    if not plugins:
        return
    lock_path = profile / "pnpm-lock.yaml"
    if not lock_path.is_file() or lock_path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("Installed plugins require a bounded native pnpm lockfile")
    lock = yaml.safe_load(lock_path.read_text())
    try:
        dependencies = lock["importers"]["."]["dependencies"]
        if set(dependencies) != set(names):
            raise ValueError("Native lock dependencies differ from admitted plugins")
        for item in plugins:
            name, version, source = item["name"], item["version"], item["source"]
            spec, registry = _source_spec(item)
            entry = dependencies[name]
            if package["dependencies"][name] != spec or entry["specifier"] != spec:
                raise ValueError("Native dependency source/version differs from admission")
            actual_path = (profile / "node_modules" / name / "package.json").resolve(strict=True)
            if not actual_path.is_relative_to(profile.resolve()):
                raise ValueError("Installed package escapes the selected profile")
            actual = json.loads(actual_path.read_text())
            if actual.get("name") != name or actual.get("version") != version:
                raise ValueError("Installed package metadata differs from admitted version")
            resolved = entry["version"]
            if registry:
                if resolved.split("(", 1)[0] != version:
                    raise ValueError("Native lock version differs from admission")
                resolution = lock["packages"][name + "@" + version]["resolution"]
                expected_tarball = registry + "/" + name + "/-/" + name.split("/")[-1] + "-" + version + ".tgz"
                if resolution.get("tarball") != expected_tarball or not resolution.get("integrity"):
                    raise ValueError("Native lock cannot prove the admitted registry source")
            else:
                resolution = lock["packages"][resolved]["resolution"]
                if (resolution.get("type") != "git" or resolution.get("repo") != source["url"]
                        or resolution.get("commit") != source["commit"]
                        or resolution.get("path", "") != source.get("path", "")):
                    raise ValueError("Native lock cannot prove admitted Git source/commit/path")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Unprovable native package resolution") from exc


def _sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _profile_files(home, profile):
    root = home / "profiles" / profile
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(root.resolve()):
                raise ValueError("Profile contains an external symlink")
        if path.is_file():
            files.append(("profile/" + path.relative_to(root).as_posix(), path))
    if not any(name == "profile/package.json" for name, _ in files):
        raise ValueError("Native profile has not been prepared")
    for filename in ("cordis.yml", "cordis.yaml", "cordis.patch.yml", "package.json"):
        if (home / filename).exists():
            raise ValueError("Unlisted home-level dsh configuration is forbidden")
    return files


def artifact_inventory(home: Path, snapshot: dict, *, profile="sdk-minimal") -> dict:
    """Enumerate every selected profile file, platform bridge and pinned carrier."""
    if set(snapshot) != {"plugins", "snapshot_digest"} or not isinstance(snapshot["plugins"], list):
        raise ValueError("Invalid deployment admission snapshot")
    if hashlib.sha256(canonical_json({"plugins": snapshot["plugins"]})).hexdigest() != snapshot["snapshot_digest"]:
        raise ValueError("Invalid admission snapshot digest")
    if profile not in {"sdk-minimal", "aiops-web"}:
        raise ValueError("Unsupported deployment profile")
    package_path = home / "profiles" / profile / "package.json"
    package = json.loads(package_path.read_text())
    bundles = package.get("dsh", {}).get("profile", {}).get("bundles", [])
    approved_names = {item["name"] for item in snapshot["plugins"]}
    base_bundles = {"@deepseek-ai/dsh-sdk-minimal"}
    if profile == "aiops-web":
        from .web_profile import BUNDLES, validate
        builtins = validate(package_path.parent)
        if builtins & approved_names:
            raise ValueError("Admitted plugin conflicts with fixed Web builtin")
        base_bundles = set(BUNDLES)
    if set(bundles) != {*base_bundles, *approved_names}:
        raise ValueError("Native bundle inventory differs from the admitted profile")
    validate_installed_plugins(package_path.parent, package, snapshot["plugins"])
    selected = _profile_files(home, profile)
    selected += [("platform/" + p.name, p) for p in sorted(MODULE_ROOT.iterdir())
                 if p.is_file() and p.suffix in {".py", ".js", ".yml"}]
    if profile == "aiops-web":
        selected.append(("platform/web-packages.lock.json", MODULE_ROOT / "web-packages.lock.json"))
        selected += [("platform/" + p.relative_to(MODULE_ROOT).as_posix(), p)
                     for p in sorted((MODULE_ROOT / "web_access").rglob("*"))
                     if p.is_file() and p.suffix in {".py", ".js", ".mjs", ".json", ".patch"}]
    import aiops.contracts.dsh
    protocol_root = Path(aiops.contracts.dsh.__file__).parent
    selected += [("protocol/" + p.name, p) for p in sorted(protocol_root.glob("*.py"))]
    selected += [("protocol/security/" + p.name, p) for p in sorted((protocol_root.parent / "security").glob("*.py"))]
    selected.append(("dependencies/requirements-dsh.txt", MODULE_ROOT.parents[1] / "requirements-dsh.txt"))
    from deepseek_harness_runtime import resolve_bundled_launch_args
    import deepseek_harness
    selected += [("sdk/" + p.name, p) for p in sorted(Path(deepseek_harness.__file__).parent.glob("*.py"))]
    for index, value in enumerate(resolve_bundled_launch_args()):
        selected.append((f"runtime/carrier-{index}", Path(value)))
    # Include sidecars as well as the executable; no installed carrier can be silently substituted.
    carrier_root = Path(resolve_bundled_launch_args()[0]).parent
    for sidecar in sorted(carrier_root.iterdir()):
        if sidecar.is_file() and sidecar != Path(resolve_bundled_launch_args()[0]):
            selected.append(("runtime/" + sidecar.name, sidecar))
    versions = {name: importlib.metadata.version(name) for name in
                ("deepseek-harness-sdk", "deepseek-harness-runtime-bin", "pydantic", "cryptography")}
    if any(versions[n] != DSH_RELEASE for n in ("deepseek-harness-sdk", "deepseek-harness-runtime-bin")):
        raise ValueError("Unexpected dsh runtime release")
    return {"format": 1, "profile": profile, "versions": versions,
            "admission_snapshot": snapshot,
            "artifacts": [{"path": name, "sha256": _sha(path)} for name, path in sorted(selected)]}


def prepare(home: Path, snapshot: dict, evidence_path: Path, gateway_manifest_path: Path,
            *, tool_path=None, registry_ca=None):
    """Trusted deployment preparation only; not invoked by runtime HTTP or a model."""
    from deepseek_harness_runtime import resolve_bundled_launch_args
    home.mkdir(parents=True, exist_ok=True)
    cache = home.parent / "prepare-cache"
    cache.mkdir(exist_ok=True)
    env = {"PATH": tool_path or os.defpath, "DSH_HOME": str(home), "HOME": str(cache),
           "TMPDIR": str(cache), "NO_COLOR": "1", "CI": "true",
           # pnpm 11 reads its native prefix; npm_config_* is ignored.
           "pnpm_config_lockfile_include_tarball_url": "true", "pnpm_config_save_exact": "true"}
    if registry_ca:
        env["NODE_EXTRA_CA_CERTS"] = str(registry_ca)
    subprocess.run([*resolve_bundled_launch_args(), "--profile", "sdk-minimal", "--dump-default-config"],
                   env=env, check=True,
                   stdout=subprocess.DEVNULL, timeout=30)
    for item in snapshot["plugins"]:
        spec, registry = _source_spec(item)
        install_env = {**env, **({"pnpm_config_registry": registry} if registry else {})}
        target = item["name"] + "@" + spec if registry else spec
        subprocess.run([*resolve_bundled_launch_args(), "plugin", "--profile", "sdk-minimal", "add", target],
                       env=install_env, check=True, stdout=subprocess.DEVNULL, timeout=120)
    return record_installed(home, snapshot, evidence_path, gateway_manifest_path)


def record_installed(home: Path, snapshot: dict, evidence_path: Path, gateway_manifest_path: Path,
                     *, profile="sdk-minimal"):
    """Verify and seal native installer output transferred by trusted deployment."""
    evidence = artifact_inventory(home, snapshot, profile=profile)
    digest = hashlib.sha256(canonical_json(evidence)).hexdigest()
    evidence_path.write_bytes(canonical_json(evidence) + b"\n")
    gateway_manifest_path.write_bytes(canonical_json({"profile_digest": digest, "admission_snapshot": snapshot}) + b"\n")
    return digest


def verifier(home: Path, evidence_path: Path, gateway_manifest_path: Path):
    """Return a verifier which calculates identity from actual selected artifacts."""
    expected = json.loads(evidence_path.read_text())
    gateway_manifest = json.loads(gateway_manifest_path.read_text())
    if set(gateway_manifest) != {"profile_digest", "admission_snapshot"}:
        raise ValueError("Invalid Gateway profile manifest")

    def verify():
        actual = artifact_inventory(home, gateway_manifest["admission_snapshot"], profile=expected["profile"])
        if actual != expected:
            raise ValueError("Runtime artifacts differ from the prepared evidence")
        digest = hashlib.sha256(canonical_json(actual)).hexdigest()
        if digest != gateway_manifest["profile_digest"]:
            raise ValueError("Runtime profile digest mismatch")
        return digest
    return verify


def selected_profile(evidence_path: Path):
    """Deployment chooses the sealed profile; neither HTTP nor model input does."""
    profile = json.loads(evidence_path.read_text())["profile"]
    if profile not in {"sdk-minimal", "aiops-web"}:
        raise ValueError("Unsupported deployment profile")
    return profile


def main():
    parser = argparse.ArgumentParser(description="Prepare a trusted native dsh profile and SHA-256 evidence")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--admission-snapshot", required=True, type=Path)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--gateway-manifest", required=True, type=Path)
    parser.add_argument("--tool-path", help="Trusted PATH containing the deployment's native pnpm/node")
    parser.add_argument("--registry-ca", type=Path)
    parser.add_argument("--record-installed", action="store_true", help="Verify already prepared native artifacts without installing")
    parser.add_argument("--profile", choices=("sdk-minimal", "aiops-web"), default="sdk-minimal")
    args = parser.parse_args()
    snapshot = json.loads(args.admission_snapshot.read_text())
    if args.record_installed:
        record_installed(args.home.resolve(), snapshot, args.evidence, args.gateway_manifest, profile=args.profile)
    else:
        if args.profile != "sdk-minimal":
            parser.error("Prepare Web archives with web_profile first, then --record-installed --profile aiops-web")
        prepare(args.home.resolve(), snapshot, args.evidence, args.gateway_manifest,
                tool_path=args.tool_path, registry_ca=args.registry_ca)


if __name__ == "__main__":
    main()
