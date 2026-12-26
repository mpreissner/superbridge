# Spec: release check in the Proxmox deploy script

## Problem

`deploy/proxmox/superbridge-deploy.sh` deploys whatever tree it runs from. A
user who cloned months ago upgrades their container to old code without
knowing a newer release exists.

## Behaviour

1. **Check.** After the log starts, `preflight` asks GitHub for the latest
   release:
   `curl -fsS --max-time 5 https://api.github.com/repos/mpreissner/superbridge/releases/latest`
   (public, no token). It reads `tag_name` and strips a leading `v`. The
   result must look like a version (`^[0-9]+(\.[0-9]+)*$`); anything else
   counts as no answer. No network, a rate limit, no releases yet or a parse
   failure: log one line and carry on. The check never fails the deploy.
2. **Compare** with `VERSION` using `sort -V`. If they are equal, or the local
   copy is newer (a dev tree), print nothing beyond the log line.
3. **Newer release in a clean git checkout** (`git -C $REPO rev-parse` works
   and the working tree and index are clean): ask
   `Switch this checkout to vX.Y.Z and restart?` (default yes).
   - Yes: `git fetch --tags origin`, then `git checkout vX.Y.Z` (detached
     HEAD, which is fine for a deploy copy). Run `cleanup` (restores the
     terminal fds, removes the temp dir), clear the EXIT trap, and `exec` the
     script again with `SB_SKIP_UPDATE_CHECK=1` so the new copy doesn't
     check again. A failed fetch or checkout: warn and continue on the
     current version.
   - No: continue on the current version.
4. **Newer release in a git checkout with local changes**: warn that it
   won't switch a modified checkout, print the release URL, and continue.
5. **Newer release, not a git checkout** (a tarball or copied tree): print
   `SuperBridge vX.Y.Z is available (this copy is A.B.C)` and the releases URL,
   and continue.
6. **Scan list.** When a release version is known, the list's VERSION column
   marks containers older than it: `0.5.4 (0.6.0 available)`. Nothing is marked
   when the check got no answer.
7. **Opt out.** `SB_SKIP_UPDATE_CHECK=1` skips the check (offline nodes, or
   pinned versions).

The check follows published releases, not the dev branch.

## Not in scope

- Downloading release tarballs for non-git copies.
- Checking the version of the deploy script separately from the tree: they
  are one tree.

## Tests

- `bash -n`, shellcheck clean at warning level.
- Run the check function standalone against: the live API; an unreachable
  URL (quiet skip); a bogus `tag_name` (ignored); equal, older and newer
  versions (only newer triggers).
- On a Proxmox node: an old tag checkout switches and re-execs once; a
  modified checkout only warns; a `git archive` copy only prints the notice.
