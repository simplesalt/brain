#!/usr/bin/env python3
import argparse
import base64
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REGISTRY_HOST = "https://ghcr.io"
CHART_REPOSITORY = "simplesalt/charts/builder"
HARNESS_REPOSITORY = "simplesalt/brain/harness/builder"
HARNESS_IMAGE = f"ghcr.io/{HARNESS_REPOSITORY}"
PROJECT_HARNESS_REPOSITORY = "simplesalt/harnesses/project-agent"
PROJECT_HARNESS_IMAGE = f"ghcr.io/{PROJECT_HARNESS_REPOSITORY}"
PROJECT_HARNESS_TOKEN_VARIABLE = "PROJECT_HARNESS_TOKEN"
PROJECT_HARNESS_TAG = "latest"
MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
REQUEST_ATTEMPTS = 3

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_FILES = (
    REPO_ROOT / "manifests" / "coding-rc.yaml",
    REPO_ROOT / "manifests" / "coding-fe.yaml",
)

SELECT_BUILDER_RELEASES = 'select(.kind == "HelmRelease" and .spec.chart.spec.chart == "builder")'
CHART_VERSION_FIELD = ".spec.chart.spec.version"
PLAIN_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
NEXT_LINK = re.compile(r"<([^>]+)>\s*;\s*rel=\"?next\"?")


class RegistryError(Exception):
    pass


def open_with_retries(request):
    for attempt in range(1, REQUEST_ATTEMPTS + 1):
        try:
            return urllib.request.urlopen(request, timeout=30)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            if attempt == REQUEST_ATTEMPTS:
                raise RegistryError(f"registry request failed: {request.full_url}: {error}")
            time.sleep(2 * attempt)


def registry_headers(repository, password=None):
    scope = urllib.parse.quote(f"repository:{repository}:pull", safe=":/")
    request = urllib.request.Request(f"{REGISTRY_HOST}/token?scope={scope}")
    if password:
        credentials = f"{os.environ.get('GITHUB_ACTOR', 'token')}:{password}"
        request.add_header("Authorization", "Basic " + base64.b64encode(credentials.encode()).decode())
    with open_with_retries(request) as response:
        return {"Authorization": f"Bearer {json.load(response)['token']}", "Accept": MANIFEST_MEDIA_TYPE}


def published_versions(repository, headers):
    url = f"{REGISTRY_HOST}/v2/{repository}/tags/list?n=1000"
    tags = []
    while url:
        request = urllib.request.Request(url, headers={"Authorization": headers["Authorization"]})
        with open_with_retries(request) as response:
            tags.extend(json.load(response).get("tags") or [])
            next_link = NEXT_LINK.search(response.headers.get("Link", ""))
        url = urllib.parse.urljoin(url, next_link.group(1)) if next_link else None
    versions = [tag for tag in tags if PLAIN_VERSION.match(tag)]
    if not versions:
        raise RegistryError(f"no X.Y.Z tags published for {repository}")
    return versions


def published_digest(repository, headers, tag):
    request = urllib.request.Request(f"{REGISTRY_HOST}/v2/{repository}/manifests/{tag}", method="HEAD", headers=headers)
    with open_with_retries(request) as response:
        digest = response.headers.get("Docker-Content-Digest", "")
    if not IMAGE_DIGEST.match(digest):
        raise RegistryError(f"registry gave no digest for {repository}:{tag}")
    return digest


def version_key(tag):
    return tuple(int(part) for part in tag.split("."))


def newest_chart_version(ceiling):
    versions = published_versions(CHART_REPOSITORY, registry_headers(CHART_REPOSITORY))
    if ceiling:
        versions = [version for version in versions if version_key(version) < version_key(ceiling)]
    if not versions:
        raise SystemExit(f"no version of {CHART_REPOSITORY} published below {ceiling}")
    return max(versions, key=version_key)


def harness_digests(repository, headers):
    return {
        version: published_digest(repository, headers, version)
        for version in published_versions(repository, headers)
    }


def project_harness_target(password):
    headers = registry_headers(PROJECT_HARNESS_REPOSITORY, password)
    latest = published_digest(PROJECT_HARNESS_REPOSITORY, headers, PROJECT_HARNESS_TAG)
    digests = harness_digests(PROJECT_HARNESS_REPOSITORY, headers)
    matching = [version for version, digest in digests.items() if digest == latest]
    if not matching:
        raise RegistryError(f"{PROJECT_HARNESS_TAG} ({latest}) is not the digest of any X.Y.Z tag")
    return digests, max(matching, key=version_key)


def release_pins(path, field):
    listing = subprocess.run(
        ["yq", "-N", f'{SELECT_BUILDER_RELEASES} | .metadata.name as $release | {field} | $release + " " + .', str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return [tuple(line.split(" ", 1)) for line in listing.splitlines() if line.strip()]


def write_pin(path, name, field, value):
    subprocess.run(
        ["yq", "-i",
         f"({SELECT_BUILDER_RELEASES} | select(.metadata.name == strenv(BUILDER_RELEASE)) | {field}) = strenv(PIN_VALUE)",
         str(path)],
        check=True, env={**os.environ, "BUILDER_RELEASE": name, "PIN_VALUE": value},
    )


def plan_chart_moves(target):
    moves, held, found = [], [], 0
    for path in MANIFEST_FILES:
        for name, old in release_pins(path, CHART_VERSION_FIELD):
            found += 1
            if old == target:
                continue
            if PLAIN_VERSION.match(old) and version_key(old) < version_key(target):
                moves.append((path, name, CHART_VERSION_FIELD, target, f"{name}: chart {old} -> {target}"))
            else:
                held.append(f"{name}: chart held at {old}, never lowered to {target}")
    if not found:
        raise SystemExit("no builder HelmReleases found")
    return moves, held


def plan_harness_moves(image, label, digests, target):
    field = f'.spec.values.harness.images[] | select(.repository == "{image}") | .digest'
    versions = {digest: version for version, digest in sorted(digests.items(), key=lambda item: version_key(item[0]))}
    moves, held, found = [], [], 0
    for path in MANIFEST_FILES:
        for name, old in release_pins(path, field):
            found += 1
            if old == digests[target]:
                continue
            old_version = versions.get(old)
            if old_version and version_key(old_version) < version_key(target):
                moves.append((path, name, field, digests[target],
                              f"{name}: {label} {old_version} -> {target} ({digests[target]})"))
            else:
                held.append(f"{name}: {label} held at {old}, not an older published version than {target}")
    return moves, held, found


def plan_project_harness_moves():
    password = os.environ.get(PROJECT_HARNESS_TOKEN_VARIABLE, "").strip()
    if not password:
        return [], [f"project harness skipped: {PROJECT_HARNESS_TOKEN_VARIABLE} is not set"]
    try:
        digests, target = project_harness_target(password)
    except (RegistryError, OSError, ValueError, KeyError, http.client.HTTPException) as error:
        return [], [f"project harness skipped: {error}"]
    moves, held, found = plan_harness_moves(PROJECT_HARNESS_IMAGE, "project harness", digests, target)
    if not found:
        return [], [f"project harness skipped: no builder HelmRelease mounts {PROJECT_HARNESS_IMAGE}"]
    return moves, held or ([] if moves else [f"project harness is already at {target}"])


def main():
    parser = argparse.ArgumentParser(
        description="Move every builder HelmRelease up to the newest published builder chart and, where it mounts it, "
                    "the newest published builder harness or the project harness tagged latest; never lower any.")
    parser.add_argument("--dry-run", action="store_true", help="print the moves without writing")
    parser.add_argument("--below", default=os.environ.get("BUILDER_VERSION_CEILING", ""),
                        help="ignore published chart versions at or above this X.Y.Z")
    args = parser.parse_args()
    if args.below and not PLAIN_VERSION.match(args.below):
        raise SystemExit(f"--below must be X.Y.Z, got {args.below!r}")

    chart_target = newest_chart_version(args.below)
    digests = harness_digests(HARNESS_REPOSITORY, registry_headers(HARNESS_REPOSITORY))
    harness_target = max(digests, key=version_key)

    chart_moves, chart_held = plan_chart_moves(chart_target)
    harness_moves, harness_held, harness_found = plan_harness_moves(HARNESS_IMAGE, "harness", digests, harness_target)
    if not harness_found:
        raise SystemExit(f"no builder HelmRelease mounts {HARNESS_IMAGE}")
    project_moves, project_held = plan_project_harness_moves()
    moves = chart_moves + harness_moves + project_moves

    for line in chart_held + harness_held + project_held:
        print(line)
    if not moves:
        print(f"no builder release moves up; newest chart is {chart_target}, newest harness is {harness_target}")
        return 0

    for path, name, field, value, line in moves:
        print(line)
        if not args.dry_run:
            write_pin(path, name, field, value)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RegistryError as error:
        sys.exit(str(error))
