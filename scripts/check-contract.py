#!/usr/bin/env python3
"""Static contract checks for the Naslos app catalog.

Runs without cluster access. Validates every `naslos-app.yaml` against the
catalog JSON Schema (`schemas/naslos-app.schema.json`), checks static template
security invariants, and (when `helm` is installed) renders every chart to
verify `capabilities: [env]` wiring and security guardrails:

    python3 scripts/check-contract.py
    python3 scripts/check-contract.py --require-jsonschema

Exit code 0 = clean, 1 = contract errors.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys

import yaml

try:
    import jsonschema
except ImportError:
    jsonschema = None

DNS1123 = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+([+-][0-9A-Za-z.-]+)?$")
RELEASE_NAME = "{{ .Release.Name }}"
ENV_SECRET_PREFIX = "naslos-env-"
ENV_CHECKSUM_ANNOTATION = "naslos.io/env-checksum"
WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
SCHEMA_PATH = os.path.join("schemas", "naslos-app.schema.json")

FORBIDDEN_DIND_BIND = re.compile(r"tcp://0\.0\.0\.0:2375|0\.0\.0\.0:2375")
FORBIDDEN_HOSTPATH_VAR_MNT = re.compile(
    r"hostPath:\s*(?:\n[ \t]+path:\s*|\{\s*path:\s*)['\"]?/var/mnt/?['\"]?(?:\s|$|,|\})"
)
FORBIDDEN_PLACEHOLDER_SECRET = re.compile(
    r"(?i)(?:change[-_]?me|MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=|dGVzbGFtYXRlLWNoYW5nZS1tZS0zMi1ieXRlLWtleSE=)"
)


def load_yaml(path: str):
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def is_dns1123_label(value: str) -> bool:
    return isinstance(value, str) and len(value) <= 63 and bool(DNS1123.match(value))


def is_root_var_mnt(path: object) -> bool:
    if not isinstance(path, str):
        return False
    stripped = path.strip()
    if not stripped or not stripped.startswith("/"):
        return False
    normalized = posixpath.normpath("/" + stripped.lstrip("/"))
    return normalized == "/var/mnt"


def check_service(service: dict) -> list[str]:
    errors = []
    name = service.get("name", "")
    if name != RELEASE_NAME and not is_dns1123_label(name):
        errors.append(f"service name {name!r} is neither a literal nor {RELEASE_NAME}")
    port = service.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        errors.append(f"service port {port!r} is not 1..65535")
    scheme = service.get("scheme")
    if scheme not in ("http", "https"):
        errors.append(f"service scheme {scheme!r} must be 'http' or 'https'")
    return errors


def check_manifest_schema(
    folder: str,
    manifest: dict,
    schema: dict,
    validator,
) -> list[str]:
    if validator is not None:
        errors = []
        for err in sorted(validator.iter_errors(manifest), key=lambda e: list(e.absolute_path)):
            path = ".".join(str(part) for part in err.absolute_path) or "<root>"
            errors.append(f"{folder}: schema violation at {path}: {err.message}")
        return errors

    # Fallback validation when the optional `jsonschema` package is not installed.
    errors: list[str] = []
    allowed_top = set(schema.get("properties", {}).keys())
    required_top = set(schema.get("required", []))
    for key in sorted(required_top - set(manifest.keys())):
        errors.append(f"{folder}: missing required manifest field {key!r}")
    for key in sorted(set(manifest.keys()) - allowed_top):
        errors.append(f"{folder}: unexpected manifest field {key!r}")

    categories = set(schema["properties"]["category"]["enum"])
    if manifest.get("category") not in categories:
        errors.append(
            f"{folder}: category {manifest.get('category')!r} not in {sorted(categories)}"
        )

    version = manifest.get("version")
    if not isinstance(version, str) or not SEMVER.match(version):
        errors.append(f"{folder}: version {version!r} is not valid semver")

    website = manifest.get("website")
    if not isinstance(website, str) or not website.startswith(("http://", "https://")):
        errors.append(f"{folder}: website {website!r} must start with http:// or https://")

    exposure = manifest.get("exposure") or {}
    if isinstance(exposure, dict):
        allowed_exp = set(schema["properties"]["exposure"]["properties"].keys())
        required_exp = set(schema["properties"]["exposure"]["required"])
        for key in sorted(required_exp - set(exposure.keys())):
            errors.append(f"{folder}: exposure missing required field {key!r}")
        for key in sorted(set(exposure.keys()) - allowed_exp):
            errors.append(f"{folder}: exposure has unexpected field {key!r}")
        for bool_key in ("tls", "auth", "localOnly", "internet"):
            if bool_key in exposure and not isinstance(exposure[bool_key], bool):
                errors.append(f"{folder}: exposure.{bool_key} must be a boolean")
        if "protectedPaths" in exposure:
            paths = exposure["protectedPaths"]
            if not isinstance(paths, list) or any(
                not isinstance(p, str) or not p.startswith("/") for p in paths
            ):
                errors.append(f"{folder}: exposure.protectedPaths must be a list of '/...' strings")

    return errors


def check_chart_sources(folder: str) -> list[str]:
    """Static checks on raw chart templates and default values."""
    errors: list[str] = []

    values_path = f"apps/{folder}/values.yaml"
    if os.path.exists(values_path):
        with open(values_path, encoding="utf-8") as handle:
            raw_values = handle.read()
        if FORBIDDEN_PLACEHOLDER_SECRET.search(raw_values):
            errors.append(
                f"{folder}: values.yaml contains a hardcoded placeholder secret "
                "(generate secrets in templates/secrets.yaml with lookup + randAlphaNum/randBytes)"
            )
        try:
            values = yaml.safe_load(raw_values) or {}
        except yaml.YAMLError as exc:
            return [f"{folder}: cannot parse values.yaml: {exc}"]
        if isinstance(values, dict) and is_root_var_mnt(values.get("hostPath")):
            errors.append(
                f"{folder}: values.yaml defaults hostPath to {values.get('hostPath')!r} "
                "(must not default to /var/mnt)"
            )

    manifest_path = f"apps/{folder}/naslos-app.yaml"
    if os.path.exists(manifest_path):
        with open(manifest_path, encoding="utf-8") as handle:
            raw_manifest = handle.read()
        if FORBIDDEN_PLACEHOLDER_SECRET.search(raw_manifest):
            errors.append(
                f"{folder}: naslos-app.yaml contains a hardcoded placeholder secret default"
            )

    template_paths = sorted(glob.glob(f"apps/{folder}/templates/**/*", recursive=True))
    for path in template_paths:
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as handle:
            content = handle.read()
        if FORBIDDEN_DIND_BIND.search(content):
            errors.append(
                f"{folder}: {path} binds Docker daemon to 0.0.0.0:2375 "
                "(must bind to 127.0.0.1:2375 only)"
            )
        if FORBIDDEN_HOSTPATH_VAR_MNT.search(content):
            errors.append(
                f"{folder}: {path} declares a literal hostPath pointing at /var/mnt"
            )
        if FORBIDDEN_PLACEHOLDER_SECRET.search(content):
            errors.append(
                f"{folder}: {path} contains a hardcoded placeholder secret"
            )

    return errors


def check_rendered_chart(folder: str, manifest: dict) -> list[str]:
    """Render a chart with default values and check runtime contract invariants."""
    helm = shutil.which("helm")
    if not helm:
        print(f"warning: helm not found; skipping render check for {folder}", file=sys.stderr)
        return []

    try:
        rendered = subprocess.run(
            [helm, "template", folder, f"apps/{folder}", "-n", "naslos-app-1"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip().splitlines()
        return [f"{folder}: helm template failed: {detail[-1] if detail else exc.returncode}"]

    errors: list[str] = []
    is_privileged = bool(manifest.get("privileged", False))
    exposure = manifest.get("exposure") or {}
    if isinstance(exposure, dict) and not is_privileged and exposure.get("tls") is not True:
        errors.append(f"{folder}: baseline app exposure.tls must default to true")

    capabilities = manifest.get("capabilities")
    expects_env = isinstance(capabilities, list) and "env" in capabilities
    secret_name = f"{ENV_SECRET_PREFIX}{folder}"
    wired = False

    try:
        documents = [doc for doc in yaml.safe_load_all(rendered) if doc]
    except yaml.YAMLError as exc:
        return [f"{folder}: rendered output is not valid YAML: {exc}"]

    for document in documents:
        if document.get("kind") not in WORKLOAD_KINDS:
            continue
        workload_name = (document.get("metadata") or {}).get("name")
        template = (document.get("spec") or {}).get("template") or {}
        annotations = (template.get("metadata") or {}).get("annotations") or {}
        pod_spec = template.get("spec") or {}
        containers = pod_spec.get("containers") or []
        init_containers = pod_spec.get("initContainers") or []

        if pod_spec.get("automountServiceAccountToken") is not False:
            errors.append(
                f"{folder}: workload {workload_name!r} must set automountServiceAccountToken: false"
            )

        pod_sc = pod_spec.get("securityContext") or {}
        seccomp = pod_sc.get("seccompProfile") or {}
        if seccomp.get("type") != "RuntimeDefault":
            errors.append(
                f"{folder}: workload {workload_name!r} must set "
                "securityContext.seccompProfile.type: RuntimeDefault"
            )

        for container in list(containers) + list(init_containers):
            cname = container.get("name")
            c_sc = container.get("securityContext") or {}
            if not c_sc.get("privileged") and c_sc.get("allowPrivilegeEscalation") is not False:
                errors.append(
                    f"{folder}: container {cname!r} must set "
                    "securityContext.allowPrivilegeEscalation: false"
                )
            res = container.get("resources") or {}
            if not res.get("requests") or not res.get("limits"):
                errors.append(
                    f"{folder}: container {cname!r} must declare both resources.requests and resources.limits"
                )
            for field in ("command", "args"):
                tokens = container.get(field) or []
                for token in tokens:
                    if isinstance(token, str) and FORBIDDEN_DIND_BIND.search(token):
                        errors.append(
                            f"{folder}: container {cname!r} {field} exposes unauthenticated "
                            f"Docker daemon on 0.0.0.0:2375 ({token!r}); bind to 127.0.0.1:2375"
                        )

        if expects_env:
            for container in containers:
                for entry in container.get("envFrom") or []:
                    reference = entry.get("secretRef") or {}
                    if reference.get("name") != secret_name:
                        continue
                    wired = True
                    if reference.get("optional") is not True:
                        errors.append(
                            f"{folder}: container {container.get('name')!r} envFrom "
                            f"secretRef {secret_name!r} must be optional: true"
                        )
                    if ENV_CHECKSUM_ANNOTATION not in annotations:
                        errors.append(
                            f"{folder}: workload {workload_name!r} "
                            f"references {secret_name!r} but its pod template has no "
                            f"{ENV_CHECKSUM_ANNOTATION} annotation"
                        )

        for volume in pod_spec.get("volumes") or []:
            host_path = volume.get("hostPath")
            if not isinstance(host_path, dict):
                continue
            raw_path = host_path.get("path")
            if is_root_var_mnt(raw_path):
                errors.append(
                    f"{folder}: workload {workload_name!r} volume {volume.get('name')!r} "
                    f"mounts hostPath {raw_path!r} by default (must not expose /var/mnt)"
                )
            if not is_privileged:
                errors.append(
                    f"{folder}: baseline workload {workload_name!r} volume "
                    f"{volume.get('name')!r} declares hostPath {raw_path!r} "
                    "(forbidden by PSA baseline)"
                )

    if expects_env and not wired:
        errors.append(
            f"{folder}: declares capabilities: [env] but no rendered container "
            f"references the {secret_name!r} Secret via envFrom"
        )
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate NaslosCharts catalog contract.")
    parser.add_argument(
        "--require-jsonschema",
        action="store_true",
        help="Fail if the Python `jsonschema` package is not installed.",
    )
    args = parser.parse_args()

    if not os.path.exists(SCHEMA_PATH):
        print(f"catalog contract: missing schema file {SCHEMA_PATH}", file=sys.stderr)
        return 1

    with open(SCHEMA_PATH, encoding="utf-8") as handle:
        schema = json.load(handle)

    validator = None
    if jsonschema is not None:
        jsonschema.Draft7Validator.check_schema(schema)
        validator = jsonschema.Draft7Validator(schema)
    elif args.require_jsonschema:
        print(
            "catalog contract: python `jsonschema` package is required (--require-jsonschema)",
            file=sys.stderr,
        )
        return 1

    errors: list[str] = []
    apps = 0

    for manifest_path in sorted(glob.glob("apps/*/naslos-app.yaml")):
        folder = manifest_path.split("/")[1]
        apps += 1
        try:
            manifest = load_yaml(manifest_path)
            chart = load_yaml(f"apps/{folder}/Chart.yaml")
        except yaml.YAMLError as exc:
            errors.append(f"{folder}: cannot parse YAML: {exc}")
            continue

        errors.extend(check_manifest_schema(folder, manifest, schema, validator))

        name = manifest.get("name")
        if not (folder == chart.get("name") == name):
            errors.append(
                f"{folder}: folder={folder!r} chart={chart.get('name')!r} manifest={name!r}"
            )
        if not is_dns1123_label(folder):
            errors.append(f"{folder}: not a DNS-1123 label")
        if chart.get("version") != manifest.get("version"):
            errors.append(
                f"{folder}: Chart.yaml version {chart.get('version')!r} != "
                f"naslos-app.yaml version {manifest.get('version')!r}"
            )

        services = manifest.get("services") or []
        if not isinstance(services, list):
            errors.append(f"{folder}: services must be a list")
            services = []
        for service in services:
            if not isinstance(service, dict):
                errors.append(f"{folder}: service entry is not a mapping")
                continue
            errors.extend(f"{folder}: {message}" for message in check_service(service))

        exposure = manifest.get("exposure") or {}
        if not isinstance(exposure, dict):
            errors.append(f"{folder}: exposure must be a mapping")
            exposure = {}
        subdomain = exposure.get("subdomain", "")
        if subdomain and not is_dns1123_label(subdomain):
            errors.append(f"{folder}: exposure.subdomain {subdomain!r} is not a DNS-1123 label")
        auth = exposure.get("auth")
        if not isinstance(auth, bool):
            errors.append(f"{folder}: exposure.auth must be a boolean")
        if not isinstance(exposure.get("internet"), bool):
            errors.append(f"{folder}: exposure.internet must be a boolean")

        values = manifest.get("defaultValues") or {}
        if values.get("disableAuth") is True and auth is not True:
            errors.append(
                f"{folder}: disableAuth is true (no app login) but exposure.auth is not true"
            )

        capabilities = manifest.get("capabilities") or []
        if not isinstance(capabilities, list) or any(
            not isinstance(capability, str) for capability in capabilities
        ):
            errors.append(f"{folder}: capabilities must be a list of strings")

        errors.extend(check_chart_sources(folder))
        errors.extend(check_rendered_chart(folder, manifest))

    if errors:
        print(f"catalog contract: {len(errors)} error(s) across {apps} app(s)", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print(f"catalog contract: {apps} app(s) OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
