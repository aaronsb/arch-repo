"""Update the rolling pacman release under the publish-release lock."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import tarfile


def run(*args):
    subprocess.run(args, check=True)


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True).strip()


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_index(path):
    """Map package names to the exact archives the signed index describes."""
    entries = {}
    with tarfile.open(path, "r:gz") as archive:
        for entry in archive:
            if not entry.name.endswith("/desc"):
                continue
            lines = archive.extractfile(entry).read().decode().splitlines()
            name = lines[lines.index("%NAME%") + 1]
            filename = lines[lines.index("%FILENAME%") + 1]
            digest = lines[lines.index("%SHA256SUM%") + 1]
            if name in entries or Path(filename).name != filename:
                raise ValueError(f"Invalid entry for {name} in {path}")
            entries[name] = (filename, digest)
    return entries


def targets(recipes, artifacts):
    wanted = {}
    for recipe in recipes.glob("*/PKGBUILD"):
        name = recipe.parent.name
        filename = (artifacts / f"{name}.target").read_text().strip()
        if not re.fullmatch(re.escape(name) + r"-[\w.+:@~]+-[\d.]+-[\w]+\.pkg\.tar\.zst", filename):
            raise ValueError(f"Invalid build target for {name}: {filename}")
        wanted[name] = filename
    if not wanted:
        raise ValueError("No packages discovered")
    return wanted


def download(directory, *names):
    patterns = [arg for name in names for arg in ("--pattern", name)]
    gh("release", "download", "repo", "--dir", directory, *patterns)


def verify(keyring, path):
    run("gpgv", "--keyring", keyring, f"{path}.sig", path)


def release_assets():
    # A failed request must never be interpreted as an empty repository.
    response = gh("api", f"repos/{os.environ['GH_REPO']}/releases", "--paginate",
                  "--jq", '.[] | select(.tag_name == "repo") | .assets')
    if not response:
        return None
    return {a["name"]: a["digest"] for a in json.loads(response)}


def matches(assets, path):
    return assets.get(path.name) == f"sha256:{sha256(path)}"


def load_indexes(indexes, assets, keyring):
    # Update the .tar.gz pair first, then the short names pacman requests.
    # Either complete, signed pair can recover an interrupted metadata upload.
    directory = indexes[0].parent
    for short in (False, True):
        names = [p.name.removesuffix(".tar.gz") if short else p.name for p in indexes]
        names = [name + suffix for name in names for suffix in ("", ".sig")]
        if not all(name in assets for name in names):
            continue
        download(directory, *names)
        if short:
            for path in indexes:
                for suffix in ("", ".sig"):
                    source = path.name.removesuffix(".tar.gz") + suffix
                    (directory / source).replace(Path(f"{path}{suffix}"))
        try:
            for path in indexes:
                verify(keyring, path)
        except subprocess.CalledProcessError:
            continue
        previous = read_index(indexes[0])
        if previous and previous == read_index(indexes[1]):
            for filename, digest in previous.values():
                if assets.get(filename) != f"sha256:{digest}" or not assets.get(filename + ".sig"):
                    raise ValueError(f"Missing or mismatched release asset: {filename}")
            return previous
    raise ValueError("No consistent pair of signed repository indexes")


def publish(directory, wanted, artifacts, keyring, key, repo):
    # Re-read under the lock. The release may have moved during the build.
    assets = release_assets()
    indexes = [directory / f"{repo}.{ext}.tar.gz" for ext in ("db", "files")]
    db = indexes[0]
    previous = load_indexes(indexes, assets, keyring) if assets is not None else {}

    expected = {}
    additions = []
    uploads = []
    for name, filename in sorted(wanted.items()):
        if name in previous and previous[name][0] == filename:
            # A concurrent job may already have published this filename.
            # Its bytes win, even if we also have a freshly built artifact.
            expected[name] = previous[name]
            continue
        package = artifacts / filename
        if assets and filename in assets:
            # Interrupted after uploading the package but before the indexes.
            # Only a previously signed archive may be adopted on retry.
            package = directory / filename
            download(directory, filename, filename + ".sig")
            verify(keyring, package)
        else:
            if not package.is_file():
                raise ValueError(f"No built or published archive for {filename}")
            run("gpg", "--batch", "--detach-sign", "--no-armor", "-u", key, package)
            uploads.extend([package, Path(f"{package}.sig")])
        additions.append(package)
        expected[name] = (filename, sha256(package))

    removed = sorted(previous.keys() - wanted.keys())
    print(f"{len(wanted) - len(additions)} reused, {len(additions)} added, {len(removed)} removed")

    # repo-add updates the matching .files database too. Never upload its
    # .old files or any unrelated files from the build artifacts.
    if additions:
        run("repo-add", db, *additions)
    if removed:
        run("repo-remove", db, *removed)
    archives = []
    aliases = []
    for path in indexes:
        if read_index(path) != expected:
            raise ValueError(f"Incorrect package set or checksums in {path}")
        if additions or removed:
            run("gpg", "--batch", "--yes", "--detach-sign", "--no-armor", "-u", key, path)
            verify(keyring, path)
        alias = directory / path.name.removesuffix(".tar.gz")
        for suffix in ("", ".sig"):
            link = Path(f"{alias}{suffix}")
            link.unlink(missing_ok=True)  # repo-add creates symlinks
            shutil.copyfile(f"{path}{suffix}", link)
            archives.append(Path(f"{path}{suffix}"))
            aliases.append(link)

    if assets is None:
        gh("release", "create", "repo", "--latest", "--title", "pacman repository",
           "--notes", "Rolling release. See the README for pacman.conf.", *uploads, *archives, *aliases)
        return

    # Package files are immutable. Only the small, signed indexes are mutable.
    # Leave every currently referenced archive available until the switch.
    if uploads:
        gh("release", "upload", "repo", *uploads)
    for group in (archives, aliases):
        if not all(matches(assets, p) for p in group):
            gh("release", "upload", "repo", "--clobber", *group)
    for filename, _ in sorted(set(previous.values()) - set(expected.values())):
        for suffix in ("", ".sig"):
            gh("release", "delete-asset", "repo", filename + suffix, "--yes")


def main():
    head = gh("api", f"repos/{os.environ['GH_REPO']}/commits/main", "--jq", ".sha")
    if head != os.environ["GITHUB_SHA"]:
        print("Skipping superseded run")
        return
    recipes = Path("PKGBUILDs")
    artifacts = Path("artifacts")
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        keyring = directory / "signing.gpg"
        run("gpg", "--batch", "--dearmor", "--output", keyring, recipes / "arch-repo-signing.key")
        publish(directory, targets(recipes, artifacts), artifacts, keyring,
                Path("/tmp/fpr").read_text().strip(), os.environ["REPO_NAME"])
    # Even a no-op pacman run may need to retry a failed AUR push.
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print("current=true", file=output)


if __name__ == "__main__":
    main()
