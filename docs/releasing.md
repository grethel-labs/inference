# Versions and releases

## Version numbers

`MAJOR.MINOR.PATCH` in `inference/__init__.py`, following Semantic Versioning 2.0.0 for
what other programs rely on: the APIs, the commands and their JSON output, the
configuration file, the environment variables, the model table's format, the images'
paths and volumes and the OpsTend adapters' settings. [interfaces.md](interfaces.md)
lists all of it, says what is stable and how a deprecation is announced
(["Compatibility"](interfaces.md#compatibility)); `tests/contract.json` pins it.

- Before 1.0.0 any release could change these; from 1.0.0 on the rules of
  [interfaces.md](interfaces.md#compatibility) apply.
- The llama.cpp build in the image and the entries of the model table are content, not
  interface: a release of any size may change them. The changelog names the build.
- The changelog's section of a release lists what was added and changed, and under
  **Deprecated** and **Removed** what a client has to change, with what replaces it.
- The image tags are the version: `X.Y.Z` (CPU) and `X.Y.Z-vulkan`, and the gateway
  `ghcr.io/grethel-labs/inference-gateway:X.Y.Z`. There is no `latest` and no moving tag;
  use a tag with its digest.

## Making a release

1. Set the version in `inference/__init__.py`, give `CHANGELOG.md` a `## X.Y.Z (date)`
   section, and get that merged to `main` with green checks.
2. Tag that commit `vX.Y.Z` and push the tag.

[release.yml](../.github/workflows/release.yml) then: refuses a tag that is not the
version in the code, has no changelog section or is not on `main`; builds both images
and the gateway for amd64 and arm64 and pushes them by digest; runs
[scripts/ci-container.sh](../scripts/ci-container.sh) against the pushed images and
[scripts/ci-gateway.sh](../scripts/ci-gateway.sh) against the pushed gateway with the CPU
engine, on amd64 and arm64 runners; and only then sets the tags, signs, attaches SBOMs and provenance,
verifies all of it again, and creates the GitHub release with the changelog section,
the image digests, the SBOM files, the model table and the OpsTend adapter manifests
with the images pinned by tag and digest (`opstend-adapter*.yaml` and
`opstend-inference-gateway*.yaml`; the gateway's manifests in the repository name
`:unreleased` images until then, and the release refuses to leave one). Versions `0.x` are marked as pre-releases.

3. When the release exists: copy its two adapter manifests (`opstend-adapter*.yaml`,
   with the image digests) over `integration/opstend/adapter*.yaml`. The checks take the
   released image from there and try the move between it and the image being built,
   both ways, on the same data volumes.

## Checking a published image

```sh
IMAGE=ghcr.io/grethel-labs/inference@sha256:…        # from the release notes
ID=https://github.com/grethel-labs/inference/.github/workflows/release.yml@refs/tags/vX.Y.Z
ISSUER=https://token.actions.githubusercontent.com

cosign verify "$IMAGE" --certificate-identity "$ID" --certificate-oidc-issuer "$ISSUER"
cosign verify-attestation "$IMAGE" --type cyclonedx \
  --certificate-identity "$ID" --certificate-oidc-issuer "$ISSUER"      # the SBOMs
gh attestation verify "oci://$IMAGE" --repo grethel-labs/inference       # build provenance
```

The signature says: this image was built by this repository's release workflow at that
tag. It says nothing about llama.cpp's own build; its archive is taken from the upstream
release and checked against the SHA-256 in `container/engine.json`.

The SBOMs (one per architecture, also attached to the GitHub release) list the Debian
packages of the image. llama.cpp's binaries are not in them: they come from that archive,
not from a package. Their build and checksum are in `/opt/inference/engine.json` in the
image.

## Changing the engine in the image

Pick an upstream release (the current one was at least two weeks old when chosen),
write its build, date and the four archives' SHA-256 into `container/engine.json`, and
let the checks run: they start both images on both architectures with real models. The
model workflow ([models.yml](../.github/workflows/models.yml)) runs then too.
