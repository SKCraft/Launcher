#!/usr/bin/env python3
# Copyright (C) 2026 Torbikini <https://github.com/Torbikini>
"""Builds the modpacks in packs/ and publishes them to the CDN.

    python3 scripts/packs.py live       download the manifests that are live now
    python3 scripts/packs.py build      build every pack, or the packs named, into build/out
    python3 scripts/packs.py summary    say what the build changes for players and for the server
    python3 scripts/packs.py publish    upload what the build changed
    python3 scripts/packs.py vendor     upload a jar that can't be downloaded from a mod site
    python3 scripts/packs.py gc         list, or delete, the pack files that nothing uses anymore

It needs Python 3.11 or newer, with nothing installed, and Java 8 or newer to build.
The GitHub workflows run it, and it runs the same way on your own computer.

Settings come from config.json. These environment variables change them:

    PACKS_PREFIX             publish to another folder on the CDN, to test without touching the live one
    LAUNCHER_BUILDER_JAR     use this launcher-builder jar instead of downloading the one in config.json
    CURSEFORGE_API_KEY       lets the build download mods that CurseForge only gives out through its API
    BUNNY_STORAGE_URL        the storage zone, such as https://ny.storage.bunnycdn.com/my-zone (publish, vendor, gc)
    BUNNY_STORAGE_PASSWORD   the storage zone's password (publish, vendor, gc)
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text("utf-8"))

BUILD = Path(os.environ.get("PACKS_BUILD_DIR") or ROOT / "build")
OUT = BUILD / "out"    # what the folder on the CDN will hold: manifests, packs/ and libraries/
LIVE = BUILD / "live"  # the manifests that were live when the build started
CACHE = BUILD / "cache"
TOOLS = BUILD / "tools"

CDN_HOST = CONFIG["cdnHost"].rstrip("/")
PREFIX = (os.environ.get("PACKS_PREFIX") or CONFIG["prefix"]).strip("/")
CDN_URL = f"{CDN_HOST}/{PREFIX}"
# Vendored files are shared by the live folder and every test folder
VENDOR_PATH = CONFIG["prefix"].strip("/") + "/vendor"
VENDOR_URL = f"{CDN_HOST}/{VENDOR_PATH}"

MATERIALIZER = "com.skcraft.launcher.builder.packwiz.PackwizMaterializer"
BUILDER = "com.skcraft.launcher.builder.PackageBuilder"
LISTING_BUILDER = "com.skcraft.launcher.builder.PackageListingBuilder"

LISTING = "packages.json"
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"
NO_CACHE = {"Cache-Control": "no-cache"}


def die(message):
    if IN_ACTIONS:
        print(f"::error::{message}")
    sys.exit(f"error: {message}")


def warn(message):
    print(f"::warning::{message}" if IN_ACTIONS else f"warning: {message}")


def digest(path, algorithm):
    h = hashlib.new(algorithm)
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def size_text(size):
    for unit in ("bytes", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size} bytes" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024


def request(url, method="GET", data=None, headers=None):
    """Returns (status, headers, body). A 404 is returned, any other failure ends the run."""
    all_headers = {"User-Agent": "modpack-tools"}
    all_headers.update(headers or {})
    error = None

    for attempt in range(4):
        if attempt:
            time.sleep(3 * attempt)
        try:
            if hasattr(data, "seek"):
                data.seek(0)
            req = urllib.request.Request(url, data=data, method=method, headers=all_headers)
            with urllib.request.urlopen(req, timeout=300) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 404, e.headers, b""
            error = f"HTTP {e.code} {e.reason}"
            if e.code < 500 and e.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            error = str(e)

    die(f"{method} {url} failed: {error}")


def url_path(path):
    return urllib.parse.quote(str(path).replace("\\", "/"))


# ---------------------------------------------------------------------------
# Packs and tools
# ---------------------------------------------------------------------------

def pack_ids():
    """The modpacks of this repository: the folders in packs/ that have a pack.toml."""
    packs = ROOT / "packs"
    ids = sorted(p.name for p in packs.iterdir() if (p / "pack.toml").is_file()) if packs.is_dir() else []
    for pack_id in ids:
        if not SAFE_NAME.match(pack_id):
            die(f"packs/{pack_id}: a pack's folder name is in its URLs, so it can only have letters, "
                "digits, dots, dashes and underscores")
    return ids


def pack_version(pack_id):
    """The version players see: the version in pack.toml and the commit it was built from."""
    with open(ROOT / "packs" / pack_id / "pack.toml", "rb") as f:
        version = str(tomllib.load(f).get("version") or "1")

    revision = os.environ.get("PACKS_REVISION")
    if not revision:
        try:
            revision = subprocess.run(["git", "rev-parse", "--short=8", "HEAD"], cwd=ROOT, check=True,
                                      capture_output=True, text=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            revision = "local"
    return f"{version}-{revision}"


def builder_jar():
    override = os.environ.get("LAUNCHER_BUILDER_JAR")
    if override:
        if not Path(override).is_file():
            die(f"LAUNCHER_BUILDER_JAR is set to {override}, which is not a file")
        return Path(override)

    tools = CONFIG["tools"]
    version = tools.get("version")
    expected = (tools.get("sha256") or {}).get("launcher-builder")
    if not version or not expected:
        die("config.json doesn't say which launcher-builder to use. Set tools.version to a launcher release "
            "and tools.sha256.launcher-builder to the hash in that release's SHA256SUMS.txt.")

    jar = TOOLS / f"launcher-builder-{version}.jar"
    if jar.is_file() and digest(jar, "sha256") == expected:
        return jar

    url = f"https://github.com/{tools['repository']}/releases/download/v{version}/launcher-builder-{version}.jar"
    print(f"Downloading {url}")
    status, _, body = request(url)
    if status != 200:
        die(f"{url} doesn't exist. Check tools.version in config.json.")
    actual = hashlib.sha256(body).hexdigest()
    if actual != expected:
        die(f"{url} has the SHA-256 {actual}, but config.json expects {expected}")
    TOOLS.mkdir(parents=True, exist_ok=True)
    jar.write_bytes(body)
    return jar


def java(*args):
    """Run Java, show its output as it comes, and return the output."""
    command = [os.environ.get("JAVA") or "java", *[str(a) for a in args]]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               encoding="utf-8", errors="replace")
    lines = []
    for line in process.stdout:
        sys.stdout.write(line)
        lines.append(line)
    if process.wait() != 0:
        die(f"{args[2] if args[0] == '-cp' else 'java'} failed, see the output above")
    return "".join(lines)


def manifests_in(folder):
    """The manifests in a folder, by file name. A manifest is any JSON file with a list of tasks."""
    found = {}
    if folder.is_dir():
        for path in sorted(folder.glob("*.json")):
            if path.name == LISTING:
                continue
            try:
                manifest = json.loads(path.read_text("utf-8"))
            except ValueError:
                continue
            if isinstance(manifest, dict) and isinstance(manifest.get("tasks"), list):
                found[path.name] = manifest
    return found


# ---------------------------------------------------------------------------
# live
# ---------------------------------------------------------------------------

def fetch_live():
    """Download the published manifests. They are all the build needs to know about earlier builds:
    which objects are already in which pack file."""
    shutil.rmtree(LIVE, ignore_errors=True)
    LIVE.mkdir(parents=True)

    names = set()
    status, _, body = request(f"{CDN_URL}/{LISTING}", headers=NO_CACHE)
    if status == 200:
        (LIVE / LISTING).write_bytes(body)
        for package in json.loads(body).get("packages", []):
            location = str(package.get("location", ""))
            if SAFE_NAME.match(location):
                names.add(location)
            else:
                warn(f"{LISTING} lists {location}, which is not a file next to it, so it was not downloaded")
    else:
        print(f"{CDN_URL}/{LISTING} doesn't exist yet")

    for pack_id in pack_ids():
        names.update((f"{pack_id}.json", f"{pack_id}-server.json"))

    for name in sorted(names):
        status, _, body = request(f"{CDN_URL}/{name}", headers=NO_CACHE)
        if status == 200:
            (LIVE / name).write_bytes(body)
            print(f"Live: {name} (version {json.loads(body).get('version')})")
        else:
            print(f"Not published yet: {name}")


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------

def without_version(path):
    manifest = json.loads(path.read_text("utf-8"))
    manifest.pop("version", None)
    return manifest


def build(ids):
    known = pack_ids()
    for pack_id in ids:
        if pack_id not in known:
            die(f"packs/{pack_id} is not a pack: it has no pack.toml")
    ids = ids or known
    jar = builder_jar()

    # Start from what is published right now, as a computer that has never built these packs
    fetch_live()
    shutil.rmtree(OUT, ignore_errors=True)
    shutil.copytree(LIVE, OUT)

    problems = []
    for pack_id in ids:
        version = pack_version(pack_id)
        project = BUILD / "materialized" / pack_id
        print(f"\n=== {pack_id} {version}: downloading the files of the pack ===", flush=True)
        java("-cp", jar, MATERIALIZER, "--pack", ROOT / "packs" / pack_id, "--output", project,
             "--cache", CACHE, "--vendor-url", VENDOR_URL)

        for side, name in (("client", f"{pack_id}.json"), ("server", f"{pack_id}-server.json")):
            print(f"\n=== {pack_id} {version}: building {name} ===", flush=True)
            output = java("-cp", jar, BUILDER, "--name", pack_id, "--version", version, "--side", side,
                          "--input", project, "--output", OUT, "--manifest-dest", OUT / name)
            problems += [f"{name}: {line.strip()}" for line in output.splitlines() if "!! " in line]

            # A build that only changes the version is not a new version
            if (LIVE / name).is_file() and without_version(LIVE / name) == without_version(OUT / name):
                shutil.copyfile(LIVE / name, OUT / name)
                print(f"{name} is the same as the live one")

    print(f"\n=== Building {LISTING} ===", flush=True)
    java("-cp", jar, LISTING_BUILDER, "--listing", ROOT / "listing.json", "--dir", OUT, "--output", OUT / LISTING)

    for problem in problems:
        warn(problem)


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------

def files_of(manifest):
    return {task["to"]: task for task in manifest.get("tasks", []) if "to" in task and "hash" in task}


def download_size(manifest, task):
    packed = (manifest.get("objectIndex") or {}).get(task["hash"])
    return (packed or {}).get("length", task.get("size", 0))


def changed_manifests():
    """The names of the built manifests that differ from the live ones."""
    live = manifests_in(LIVE)
    return [name for name, manifest in manifests_in(OUT).items() if live.get(name) != manifest]


def listed(folder):
    """The manifests that the list of modpacks in a folder names, which are the modpacks the launcher shows."""
    path = folder / LISTING
    if not path.is_file():
        return set()
    return {str(package.get("location")) for package in json.loads(path.read_text("utf-8")).get("packages", [])}


def summary():
    live = manifests_in(LIVE)
    built = manifests_in(OUT)
    lines = [f"## Modpacks at `{CDN_URL}`", ""]

    for name in sorted(built):
        new = built[name]
        old = live.get(name)
        audience = "servers" if name.endswith("-server.json") else "players"

        if old == new:
            lines += [f"### {name}: no change", ""]
            continue

        new_files = files_of(new)
        old_files = files_of(old or {})
        added = sorted(set(new_files) - set(old_files))
        removed = sorted(set(old_files) - set(new_files))
        changed = sorted(p for p in set(new_files) & set(old_files) if new_files[p]["hash"] != old_files[p]["hash"])
        download = sum(download_size(new, new_files[p]) for p in added + changed)

        was = f"{old.get('version')} → " if old else "new, "
        lines += [f"### {name}: {was}{new.get('version')}", "",
                  f"{len(new_files)} files. An update downloads {size_text(download)} for {audience}: "
                  f"{len(added)} added, {len(changed)} changed, {len(removed)} removed.", ""]
        if old is None and len(added) > 50:
            lines += [f"Every file is new ({len(added)}).", ""]
        elif added or changed or removed:
            lines += ["| | File | Size |", "|---|---|---|"]
            lines += [f"| added | `{p}` | {size_text(new_files[p].get('size', 0))} |" for p in added]
            lines += [f"| changed | `{p}` | {size_text(new_files[p].get('size', 0))} |" for p in changed]
            lines += [f"| removed | `{p}` | |" for p in removed]
            lines.append("")
        else:
            lines += ["The files are the same. Only settings of the pack changed.", ""]

    shown, hidden = sorted(listed(OUT) - listed(LIVE)), sorted(listed(LIVE) - listed(OUT))
    if shown or hidden:
        lines += [f"### {LISTING}", ""]
        lines += [f"- The launcher will start to show `{name}`" for name in shown]
        lines += [f"- **The launcher will no longer show `{name}`**" for name in hidden]
        lines.append("")

    packs = sorted((OUT / "packs").glob("*.pack")) if (OUT / "packs").is_dir() else []
    if packs:
        lines += ["### New pack files", ""]
        lines += [f"- `{p.name}` ({size_text(p.stat().st_size)})" for p in packs]
        lines.append("")

    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")


# ---------------------------------------------------------------------------
# publish
# ---------------------------------------------------------------------------

def storage():
    url = os.environ.get("BUNNY_STORAGE_URL")
    password = os.environ.get("BUNNY_STORAGE_PASSWORD")
    if not url or not password:
        die("BUNNY_STORAGE_URL and BUNNY_STORAGE_PASSWORD have to be set")
    return url.rstrip("/"), password


def put(file, path, content_type, dry_run=False):
    """Upload a file to the storage zone. Bunny checks the SHA-256 when it receives the file."""
    print(f"{'Would upload' if dry_run else 'Uploading'} {path} ({size_text(file.stat().st_size)})", flush=True)
    if dry_run:
        return
    url, password = storage()
    with open(file, "rb") as f:
        status, _, _ = request(f"{url}/{url_path(path)}", "PUT", f, {
            "AccessKey": password,
            "Checksum": digest(file, "sha256").upper(),
            "Content-Type": content_type,
            "Content-Length": str(file.stat().st_size),
        })
    if status not in (200, 201):
        die(f"Uploading {path} failed with HTTP {status}")


def is_served(path, size):
    status, headers, _ = request(f"{CDN_URL}/{url_path(path)}", "HEAD", headers=NO_CACHE)
    return status == 200 and headers.get("Content-Length") in (None, str(size))


def wait_until(what, check):
    for attempt in range(8):
        if check():
            return
        print(f"Waiting for {what}...", flush=True)
        time.sleep(10)
    die(f"{what} is still not right. If the CDN has an old copy cached, purge it in the Bunny dashboard.")


def publish(dry_run):
    if not OUT.is_dir() or not LIVE.is_dir():
        die("There is no build to publish. Run 'build' first.")
    if not dry_run:
        storage()
    changed = changed_manifests()

    # An empty list would take every modpack out of every launcher. That is what a listing.json
    # that was never filled in does, so it is stopped here, before anything is uploaded.
    if listed(LIVE) and not listed(OUT) and (OUT / LISTING).is_file():
        die(f"listing.json lists no modpacks, but the launcher shows {', '.join(sorted(listed(LIVE)))} now. "
            "Publishing would empty the launcher's list. Add the modpacks to listing.json.")

    # 1. What the manifests point at goes first, so that no manifest ever points at a file that isn't there.
    #    These files never change once they exist: a library has its version in its path, and a pack file
    #    has the hash of its content in its name.
    uploaded = []
    for folder, content_type in (("libraries", "application/java-archive"), ("packs", "application/octet-stream")):
        for file in sorted(p for p in (OUT / folder).rglob("*") if p.is_file()) if (OUT / folder).is_dir() else []:
            relative = file.relative_to(OUT).as_posix()
            if folder == "packs" and file.suffix != ".pack":
                continue  # the pack index is this computer's own notes
            if is_served(relative, file.stat().st_size):
                continue
            put(file, f"{PREFIX}/{relative}", content_type, dry_run)
            uploaded.append(file)

    if not dry_run:
        for file in uploaded:
            relative = file.relative_to(OUT).as_posix()
            wait_until(f"{CDN_URL}/{relative}", lambda: is_served(relative, file.stat().st_size))

    # 2. The manifests. This is what gives players and servers the new version.
    for name in changed:
        put(OUT / name, f"{PREFIX}/{name}", "application/json", dry_run)

    # 3. The list of modpacks that the launcher shows
    listing = OUT / LISTING
    listing_changed = listing.is_file() and (
            not (LIVE / LISTING).is_file() or json.loads(listing.read_text("utf-8")) !=
            json.loads((LIVE / LISTING).read_text("utf-8")))
    if listing_changed:
        put(listing, f"{PREFIX}/{LISTING}", "application/json", dry_run)

    if not changed and not listing_changed:
        print("Nothing changed, so nothing was published.")
        return
    if dry_run:
        return

    for name in changed + ([LISTING] if listing_changed else []):
        expected = json.loads((OUT / name).read_text("utf-8"))

        def is_live():
            status, _, body = request(f"{CDN_URL}/{name}", headers=NO_CACHE)
            return status == 200 and json.loads(body) == expected

        wait_until(f"{CDN_URL}/{name}", is_live)
        print(f"Live: {CDN_URL}/{name}")


# ---------------------------------------------------------------------------
# vendor
# ---------------------------------------------------------------------------

def vendor(jar, destination):
    jar = Path(jar).resolve()
    if not jar.is_file():
        die(f"{jar} is not a file")

    sha1 = digest(jar, "sha1")
    path = destination or f"{sha1}/{jar.name}"
    put(jar, f"{VENDOR_PATH}/{path}", "application/java-archive")
    url = f"{VENDOR_URL}/{url_path(path)}"
    print(f"Uploaded to {url}")

    packs = (ROOT / "packs").resolve()
    if destination or packs not in jar.parents:
        return

    # A jar in a pack folder is replaced by the .pw.toml that downloads it. In a _CLIENT or _SERVER
    # folder it stays for that side only.
    toml = jar.with_name(re.sub(r"[^a-z0-9]+", "-", jar.stem.lower()).strip("-") + ".pw.toml")
    toml.write_text(
        f"name = {json.dumps(jar.stem)}\nfilename = {json.dumps(jar.name)}\n\n"
        f"[download]\nurl = {json.dumps(url)}\nhash-format = \"sha1\"\nhash = \"{sha1}\"\n",
        encoding="utf-8", newline="\n")
    jar.unlink()
    print(f"Wrote {toml.relative_to(ROOT).as_posix()} and deleted the jar")


# ---------------------------------------------------------------------------
# gc
# ---------------------------------------------------------------------------

def storage_list(path):
    url, password = storage()
    status, _, body = request(f"{url}/{url_path(path)}/", headers={"AccessKey": password, "Accept": "application/json"})
    if status == 404:
        return []
    entries = json.loads(body)
    if not isinstance(entries, list) or any("ObjectName" not in e for e in entries):
        die(f"The storage zone gave an unexpected list for {path}, so nothing was done")
    return entries


def gc(delete, days):
    url, password = storage()

    # Every manifest in the folder counts, also the ones of modpacks that are not in this repository
    used = set()
    manifest_count = 0
    for entry in storage_list(PREFIX):
        name = entry["ObjectName"]
        if entry.get("IsDirectory") or not name.endswith(".json") or name == LISTING:
            continue
        status, _, body = request(f"{url}/{url_path(PREFIX + '/' + name)}", headers={"AccessKey": password})
        try:
            objects = json.loads(body).get("objectIndex") if status == 200 else None
        except ValueError:
            objects = None
        if isinstance(objects, dict):
            manifest_count += 1
            used.update(o["pack"] for o in objects.values() if isinstance(o, dict) and o.get("pack"))
            print(f"{name} uses {len({o.get('pack') for o in objects.values() if isinstance(o, dict)})} pack file(s)")

    if not used:
        die("No manifest that uses pack files was found, so no pack file can be called unused")

    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    unused = []
    for entry in storage_list(f"{PREFIX}/packs"):
        name = entry["ObjectName"]
        if entry.get("IsDirectory") or not name.endswith(".pack") or name in used:
            continue
        try:
            changed = datetime.datetime.fromisoformat(str(entry.get("LastChanged"))[:19]).replace(
                tzinfo=datetime.timezone.utc)
        except ValueError:
            print(f"Keeping {name}: its date can't be read")
            continue
        if changed > cutoff:
            # A player who is updating right now may still be reading it
            print(f"Keeping {name}: unused, but changed less than {days} days ago")
            continue
        unused.append((name, entry.get("Length", 0)))

    print(f"\n{manifest_count} manifest(s) use {len(used)} pack file(s). "
          f"{len(unused)} pack file(s) are unused, {size_text(sum(size for _, size in unused))}:")
    for name, size in unused:
        print(f"  {name} ({size_text(size)})")
        if delete:
            status, _, _ = request(f"{url}/{url_path(f'{PREFIX}/packs/{name}')}", "DELETE",
                                   headers={"AccessKey": password})
            if status != 200:
                die(f"Deleting {name} failed with HTTP {status}")
    if unused and not delete:
        print("Nothing was deleted. Run again with --delete to delete them.")


# ---------------------------------------------------------------------------

def main():
    # The summary has characters that a Windows console can't always show
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("live")
    commands.add_parser("build").add_argument("packs", nargs="*", help="the packs to build (default: all)")
    commands.add_parser("summary")
    commands.add_parser("publish").add_argument("--dry-run", action="store_true", help="only say what would be uploaded")
    vendor_parser = commands.add_parser("vendor")
    vendor_parser.add_argument("jar")
    vendor_parser.add_argument("destination", nargs="?",
                               help="<hash>/<file name> as a build error gave it (default: <sha1>/<file name>)")
    gc_parser = commands.add_parser("gc")
    gc_parser.add_argument("--delete", action="store_true", help="delete the unused pack files (default: list them)")
    gc_parser.add_argument("--days", type=int, default=14, help="keep unused pack files that changed in this many days")
    args = parser.parse_args()

    if args.command == "live":
        fetch_live()
    elif args.command == "build":
        build(args.packs)
    elif args.command == "summary":
        summary()
    elif args.command == "publish":
        publish(args.dry_run)
    elif args.command == "vendor":
        vendor(args.jar, args.destination)
    elif args.command == "gc":
        gc(args.delete, args.days)


if __name__ == "__main__":
    main()
