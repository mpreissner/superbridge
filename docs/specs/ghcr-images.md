# Spec: published container images

## Problem

The HA add-on store can't install SuperBridge: the add-on folder has no
Dockerfile or code, so users must assemble it by hand with `ha-addon/build.sh`.
Docker users have to build locally too.

## Images

Built by `.github/workflows/images.yml` from the repo's `Dockerfile` (one
image serves Docker and the add-on; the entrypoint detects the Supervisor):

| Image | Platforms | Used by |
|---|---|---|
| `ghcr.io/mpreissner/superbridge-amd64` | linux/amd64 | HA add-on (`image: …-{arch}`) |
| `ghcr.io/mpreissner/superbridge-aarch64` | linux/arm64 | HA add-on |
| `ghcr.io/mpreissner/superbridge` | both (manifest list) | Docker / compose |

Tags: the release version (`0.6.0`, from the `v0.6.0` git tag, which must
match `VERSION`) on all three, and `latest` on the multi-arch one. The
Supervisor pulls `image:version` where version is `config.yaml`'s.

## Workflow

- **Tag `v*`:** check tag = `VERSION` = `config.yaml` version; build each arch
  on a native runner (`ubuntu-24.04`, `ubuntu-24.04-arm`), push the per-arch
  images, then combine them into the multi-arch image.
- **Weekly + manual:** rebuild the latest release tag, so Debian security
  fixes reach the images without a new release.
- **Pull requests:** build amd64 only, no push (a CI check).
- Actions pinned by commit SHA; Dependabot keeps them and the base image
  current. Only `GITHUB_TOKEN` with `packages: write` on push jobs.

## Repo changes

- `ha-addon/superbridge/config.yaml`: `image: ghcr.io/mpreissner/superbridge-{arch}`.
- `ha-addon/build.sh` drops the `image:` line, so a local build still builds.
- Compose files use `ghcr.io/mpreissner/superbridge:latest`; building from
  the checkout stays available (`docker compose build`).
- Docs: add-on install is "add repository, install"; Docker pulls.
- The store URL is given as `https://github.com/mpreissner/superbridge#main`.
  The default branch is dev, whose `config.yaml` can name a version (or
  options) with no image yet; main only moves on a release, after which the
  tag push builds the images. The few minutes between merging the release and
  the images landing are the only window where the store offers an update it
  can't pull yet.
- The weekly rebuild overwrites the same version tag. The Supervisor doesn't
  re-pull a version it has, so it reaches new installs and Docker `pull`
  users; installed add-ons pick up Debian fixes with the next release.

## Constraints

No Protect-derived JS in any image: the build context is the repo, whose
`.gitignore` and `.dockerignore` exclude it, and the Dockerfile copies only
tracked source paths.

## One-time manual step

The first push creates the packages private. Make each public in GitHub →
Packages → package settings (the API can't change user package visibility).
