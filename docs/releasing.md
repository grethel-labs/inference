# Versions and releases

## Version numbers

`MAJOR.MINOR.PATCH`, following Semantic Versioning 2.0.0 for
what other programs rely on: the APIs, the commands and their JSON output, the
configuration file, the environment variables, the model table's format, the images'
paths and volumes and the OpsTend adapters' settings. [interfaces.md](interfaces.md)
lists all of it, says what is stable and how a deprecation is announced
(["Compatibility"](interfaces.md#compatibility)); `tests/contract.json` pins it.

- Before 1.0.0 any release could change these; from 1.0.0 on the rules of
  [interfaces.md](interfaces.md#compatibility) apply.
- The llama.cpp build in the image and the entries of the model table are content, not
  interface: a release of any size may change them. The changelog names the build.
- The version comes from the commits: the titles of the merged pull requests are
  Conventional Commits. `feat:` makes a new minor version, `fix:`, `perf:`, `security:`
  and `refactor:` a patch version, a breaking change (`feat!:`, or a `BREAKING CHANGE:`
  footer) a new major version; other titles make none. The label `release:none` holds a
  merge back; `release:patch`, `release:minor` and `release:major` ask for at least that
  bump; a `Release-As: X.Y.Z` footer names the version
  ([rules](https://github.com/grethel-labs/.github/blob/main/actions/README.md)).
- The notes of a release list its commits. What a client has to change goes, under
  **Deprecated** and **Removed** with what replaces it, into `docs/releases/X.Y.Z.md` in
  the pull request that makes the change; the release puts that file first.
- The image tags are the version: `X.Y.Z` (CPU) and `X.Y.Z-vulkan`, and the gateway
  `ghcr.io/grethel-labs/inference-gateway:X.Y.Z`. There is no `latest` and no moving image
  tag; use a tag with its digest. (The Git tag `v1` moves to the newest 1.x.y release.)

## Making a release

Merge to `main`. [release.yml](../.github/workflows/release.yml) runs on every push to
`main`: it runs the checks, decides with the shared
[release-plan](https://github.com/grethel-labs/.github/tree/main/actions/release-plan)
whether the commits since the last tag make a release, and if they do: writes that
version into `inference/__init__.py` of the build; builds both images and the gateway for
amd64 and arm64 and pushes them by digest; runs
[scripts/ci-container.sh](../scripts/ci-container.sh) against the pushed images and
[scripts/ci-gateway.sh](../scripts/ci-gateway.sh) against the pushed gateway with the CPU
engine, on amd64 and arm64 runners; and only then sets the tags, signs, attaches SBOMs and provenance,
verifies all of it again, and creates the GitHub release (with
[release-publish](https://github.com/grethel-labs/.github/tree/main/actions/release-publish))
with the notes, the image digests, and, signed with Sigstore, the SBOM files, the model
table and the OpsTend adapter manifests with the images pinned by tag and digest
(`opstend-adapter*.yaml` and `opstend-inference-gateway*.yaml`; the gateway's manifests
in the repository name `:unreleased` images until then, and the release refuses to
leave one). Versions `0.x` are marked as pre-releases. A manual run of the workflow only
plans: it says which version the next release would be.

When the release exists: copy its two adapter manifests (`opstend-adapter*.yaml`,
with the image digests) over `integration/opstend/adapter*.yaml`. The checks take the
released image from there and try the move between it and the image being built,
both ways, on the same data volumes.

## Checking a published image

```sh
IMAGE=ghcr.io/grethel-labs/inference@sha256:…        # from the release notes
ID=https://github.com/grethel-labs/inference/.github/workflows/release.yml@refs/heads/main
ISSUER=https://token.actions.githubusercontent.com

cosign verify "$IMAGE" --certificate-identity "$ID" --certificate-oidc-issuer "$ISSUER"
cosign verify-attestation "$IMAGE" --type cyclonedx \
  --certificate-identity "$ID" --certificate-oidc-issuer "$ISSUER"      # the SBOMs
gh attestation verify "oci://$IMAGE" --repo grethel-labs/inference       # build provenance
```

Releases up to 1.5.0 were signed by the release workflow of their tag: for them `ID` ends
in `@refs/tags/vX.Y.Z`.

The signature says: this image was built by this repository's release workflow on
`main`. It says nothing about llama.cpp's own build; its archive is taken from the upstream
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
