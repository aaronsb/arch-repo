# arch-repo

A signed pacman repository, built by CI, for packages this fleet needs but
shouldn't take from the AUR.

## Why

The June–July 2026 "Atomic Arch" campaign adopted ~1,500 orphaned AUR packages
and modified their PKGBUILDs to pull a credential stealer. Arch disabled AUR
package adoption on 2026-07-30. The lasting lesson isn't about those specific
packages: `yay` re-fetches a PKGBUILD from the AUR on every upgrade, so any
package you install is a standing grant to whoever holds that AUR account.

This repository inverts that. Recipes live here and change only by commit. What
they fetch is pinned by hash, and — where upstream publishes signatures — that
hash is re-derived from the upstream signature at build time rather than taken
on trust.

## Using it

Add to `/etc/pacman.conf`, above the standard repositories:

```ini
[aaronsb]
Server = https://github.com/aaronsb/arch-repo/releases/latest/download
SigLevel = Required TrustedOnly
```

Import and locally sign the repository key. It ships in this repository rather
than on a keyserver — keyserver uploads can't be undone, and a fleet this size
doesn't need one:

```bash
curl -fsSL https://raw.githubusercontent.com/aaronsb/arch-repo/main/PKGBUILDs/arch-repo-signing.key \
  | sudo pacman-key --add -
sudo pacman-key --lsign-key B42E8C9BD81122E179A75A7D9B4ABFB016510B40
sudo pacman -Sy
```

One key signs the whole repository, which is the usual convention — the trust
anchor is the archive, not any one package. It is a dedicated unattended key,
deliberately unrelated to the personal key that signs commits, so revoking it
touches nothing else.

## Packages

| Package | Upstream | Provenance |
|---------|----------|------------|
| `ya-claude` | Anthropic's official Claude Desktop `.deb` | GPG-verified against Anthropic's signed apt index at build time |
| `ya-claude-code` | Anthropic's official Claude Code CLI | GPG-verified against that release's signed manifest at build time |
| `mlterm-fb` | `arakiken/mlterm`, framebuffer-only build | Hash pinned at bump time; upstream publishes no signatures |

The provenance column is the difference that matters, and it is not uniform.
The two Claude packages re-derive their payload's hash from a signature chain
during the build, so a wrong value fails twice. `mlterm-fb` can only promise
that what you install is what CI fetched — upstream signs nothing — which is
why its bumps wait for a human rather than merging themselves.

### ya-claude

Repackages the official Debian build. It is not a fork and carries no patched
code — the payload is Anthropic's, unmodified.

Its build refuses to proceed unless the whole chain holds:

1. The signing key committed at `PKGBUILDs/ya-claude/anthropic-release-signing.key`
   has fingerprint `31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE`.
2. `Release` carries a good detached signature (`Release.gpg`) from that key.
3. `Packages` matches the hash `Release` signs for it.
4. The `.deb` hash pinned in the PKGBUILD equals the one that signed index
   records for this version.

Step 4 is the one that matters and the one no AUR equivalent performs. A pinned
hash alone proves only that a payload hasn't changed since the packager wrote
the number down — it says nothing about whether that number was ever Anthropic's.
Substituting a tampered `.deb` *and* its matching hash passes `makepkg`'s own
validation and fails here.

Differences from upstream's Debian package, all forced by Arch's layout and each
verified against the resolver in `resources/app.asar`:

- `/usr/bin/virtiofsd` → `/usr/lib/virtiofsd`. The app searches `/usr/libexec`
  then `/usr/bin`, falling back to its bundled copy only on Ubuntu 22.x, so on
  Arch the system binary is the only one ever reached.
- `/usr/share/edk2/OVMF_{CODE,VARS}_4M.fd` → the `x64/` firmware. The app opens
  Debian's names and derives the VARS path from the CODE path by substring
  replacement, so both links are needed.
- The `.deb`'s maintainer scripts are discarded. They register an apt repository
  and install an AppArmor profile gated on Ubuntu's userns restriction.
- `libgcc` + `libstdc++` rather than `gcc-libs`, which is now a metapackage that
  would drag in `libasan`, `libtsan`, `libubsan`, `libgfortran` and `libquadmath`.

Computer Use is not included. Upstream doesn't ship it on Linux yet, and the
third-party patch that adds it means running a modified `app.asar` — a different
trust decision, deliberately kept out of this package.

### On the name

`ya-claude` is *yet another claude*, in the tradition of `yay` and every
`yet-another-*` before it. At the time it was written the AUR carried 74 packages
matching `claude`. Fifty-two had zero votes. Two pointed at GitHub repositories that
no longer existed.

Adding a seventy-fifth needs a reason. This one's is in the four checks above — it is
the only one that asks whether the hash it pins was ever Anthropic's.

> *"YOU CLOD!"* — Peridot, on unverified package signatures

## CI

`update.yml` polls the signed index daily and opens a PR when upstream moves;
the version and hash it writes are read only after the signature verifies.
Pull requests build and lint all packages in Arch containers. On `main`,
`build.yml` uses `makepkg --packagelist` to identify each expected archive.
It resolves `pkgver()` for Git sources first and keeps the recipe's `pkgrel`
so a packaging fix at the same commit gets its own filename.

A published filename keeps its original bytes and detached signature. To
replace a build, bump `pkgrel`. The publisher checks GitHub's asset digests
against the signed indexes and uses `repo-add` and `repo-remove` to update
only changed entries. It uploads new archives before switching the indexes
and retires superseded archives afterwards. A run with no changes leaves
the release alone and can still retry AUR publication.

GitHub replaces assets individually. If a metadata upload is interrupted,
rerun the publisher on current `main`. It can recover from either complete
signed pair of `.db` and `.files` indexes (short names or `.tar.gz`).
It stops if neither pair verifies or a referenced archive is missing or has
the wrong checksum.

Run `python -m unittest discover -s ci` as an unprivileged Arch user to test
publication with a disposable signing key and local release directory.

CI is part of the trust path — worth stating plainly. It's partly self-limiting:
verification happens inside the build, so a compromised runner can't swap the
payload without also forging Anthropic's signature. It could still tamper with
the output, which is what the repository signing key addresses.
