"""Upload an already built Maven repository to a Maven registry, without building anything.

What it does: reads a Maven repository layout from a directory (as Gradle's maven-publish
writes it to a file: repository) and uploads the files of the listed artifacts at one
version, artifact by artifact in the given order. A file under the directory that does not
belong to a listed artifact at that version, apart from the artifact-level
maven-metadata.xml of a listed artifact and its checksum files, fails the run before
anything is sent. Every file is read from the registry first: present with the same
content, it is skipped; present with another content, the run fails before any upload; absent,
it is uploaded with PUT. Inside an artifact the order is every file that is neither .pom
nor .module (each followed by its checksum files), then the .module, then the .pom, then
the artifact-level maven-metadata.xml: the registry's own merged with the new version, or
the staged one when the registry has none, with freshly computed checksum files. Only
maven-metadata.xml and its checksum files are ever written over. When the registry's
maven-metadata.xml already lists the version, it is left alone, and each of its four
checksum files that is missing or does not match it is uploaded, replacing the registry's:
this repairs an earlier run that stopped among them. A dry run reads the
registry, fails on what would fail a real run and sends no PUT. A Markdown table of every
file, its SHA-256 and its result goes to standard output and to $GITHUB_STEP_SUMMARY when
it is set.

How to run: as the composite action publish-maven-repository, which passes its inputs
through the environment, or by hand with DIRECTORY, REGISTRY, GROUP, VERSION, ARTIFACTS
(space- or newline-separated artifact ids), DRY_RUN (true or false), TOKEN and ACTOR set:

    python3 publish-maven-repository/publish_maven_repository.py

It authenticates with HTTP Basic, ACTOR and TOKEN, and never prints the token. Python 3.9
or later, standard library only.

How to test, from the repository root (no network, a fake registry, temporary directories):

    python3 -m unittest discover -s publish-maven-repository/tests -t publish-maven-repository
"""

import base64
import datetime
import hashlib
import http.client
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

CHECKSUMS = ("md5", "sha1", "sha256", "sha512")
METADATA = "maven-metadata.xml"
ATTEMPTS = 4
UPLOADED = "uploaded"
ALREADY_THERE = "already there"
WOULD_UPLOAD = "would upload"
NOT_SENT = "not sent"
GROUP_PATTERN = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")
ARTIFACT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
REGISTRY_PATTERN = re.compile(r"^https://[^\s/?#]+(/[^\s?#]*)?$")


class PublishError(Exception):
    """A reason to stop the run."""


class UrllibTransport:
    """Sends one HTTP request with Basic authentication and returns its status and body."""

    def __init__(self, actor, token, timeout=60):
        credentials = base64.b64encode(f"{actor}:{token}".encode("utf-8")).decode("ascii")
        self._authorization = "Basic " + credentials
        self._timeout = timeout

    def __call__(self, method, url, body=None):
        """Return (status, body); raise OSError when the connection fails.

        A dropped connection that http.client reports as an HTTPException (IncompleteRead,
        BadStatusLine) is raised as a ConnectionError, so that it is retried. The credentials
        are an unredirected header, so a redirect to another host never receives them.
        """
        request = urllib.request.Request(url, data=body, method=method)
        request.add_unredirected_header("Authorization", self._authorization)
        if body is not None:
            request.add_header("Content-Type", "application/octet-stream")
        try:
            try:
                with urllib.request.urlopen(request, timeout=self._timeout) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as error:
                return error.code, error.read()
        except http.client.HTTPException as error:
            raise ConnectionError(error.__class__.__name__) from None


class Registry:
    """Reads and writes files of a Maven registry through an injected transport.

    The transport is a callable (method, url, body) -> (status, body) that raises OSError
    or http.client.HTTPException when the connection fails. A 5xx answer or a connection
    error is retried.
    """

    def __init__(self, base_url, transport, attempts=ATTEMPTS, sleep=time.sleep):
        self._base = base_url.rstrip("/")
        self._transport = transport
        self._attempts = attempts
        self._sleep = sleep

    def url(self, path):
        """Return the URL of a path of the repository layout."""
        return self._base + "/" + urllib.parse.quote(path)

    def _send(self, method, path, body=None):
        url = self.url(path)
        last = ""
        for attempt in range(1, self._attempts + 1):
            try:
                status, content = self._transport(method, url, body)
            except (OSError, http.client.HTTPException) as error:
                last = f"connection error ({error.__class__.__name__})"
            else:
                if status < 500:
                    return status, content
                last = f"HTTP {status}"
            if attempt < self._attempts:
                self._sleep(2 ** attempt)
        raise PublishError(f"{method} {url} failed {self._attempts} times, last with {last}")

    def read(self, path):
        """Return the content of a file, or None when the registry answers 404."""
        status, content = self._send("GET", path)
        if status == 200:
            return content
        if status == 404:
            return None
        raise PublishError(f"GET {self.url(path)} answered HTTP {status}")

    def write(self, path, content):
        """Upload a file with PUT."""
        status, _ = self._send("PUT", path, content)
        if status not in (200, 201, 202, 204):
            raise PublishError(f"PUT {self.url(path)} answered HTTP {status}")


class ArtifactPlan:
    """The version files of one artifact in upload order, and the path of its metadata."""

    def __init__(self, artifact, files, metadata):
        self.artifact = artifact
        self.files = files
        self.metadata = metadata


class Report:
    """The rows of the summary table: file, SHA-256 and result."""

    def __init__(self):
        self.rows = []

    def add(self, path, digest, result):
        """Add a row and return it, so that its result can change once it is uploaded."""
        row = [path, digest, result]
        self.rows.append(row)
        return row

    def markdown(self):
        """Return the table in Markdown."""
        lines = ["| File | SHA-256 | Result |", "|---|---|---|"]
        lines.extend(f"| `{path}` | `{digest}` | {result} |" for path, digest, result in self.rows)
        return "\n".join(lines)


def sha256(content):
    """Return the SHA-256 of bytes in hexadecimal."""
    return hashlib.sha256(content).hexdigest()


def checksum_files(content):
    """Return the suffix and the content of each checksum file of bytes."""
    return [(name, hashlib.new(name, content).hexdigest().encode("ascii")) for name in CHECKSUMS]


def checksum_suffix(name):
    """Return the checksum algorithm that a file name ends with, or None."""
    stem, _, suffix = name.rpartition(".")
    return suffix if stem and suffix in CHECKSUMS else None


def version_key(version):
    """Order versions by the numbers of their dotted parts, 5.9.0 before 5.10.0."""
    key = []
    for part in version.split("."):
        match = re.match(r"^(\d+)(.*)$", part)
        if match:
            key.append((int(match.group(1)), 0 if match.group(2) else 1, match.group(2)))
        else:
            key.append((-1, 0, part))
    return tuple(key)


def upload_order(names):
    """Order the files of a version folder; return them and the checksum files without a file."""
    present = set(names)
    orphans = sorted(n for n in names if checksum_suffix(n) and n.rpartition(".")[0] not in present)
    bases = [n for n in names if not checksum_suffix(n)]

    def rank(name):
        if name.endswith(".pom"):
            return 2
        if name.endswith(".module"):
            return 1
        return 0

    ordered = []
    for base in sorted(bases, key=lambda name: (rank(name), name)):
        ordered.append(base)
        ordered.extend(f"{base}.{suffix}" for suffix in CHECKSUMS if f"{base}.{suffix}" in present)
    return ordered, orphans


def list_files(directory):
    """Return the paths of every file under a directory, relative and with forward slashes."""
    paths = []
    for root, folders, files in os.walk(directory):
        folders.sort()
        for name in sorted(files):
            full = os.path.join(root, name)
            relative = os.path.relpath(full, directory).replace(os.sep, "/")
            if os.path.islink(full) or not os.path.isfile(full):
                raise PublishError(f"{relative} is not a regular file")
            paths.append(relative)
    return paths


def plan(directory, group, version, artifacts):
    """Return an ArtifactPlan per artifact, in order; refuse stray files and missing folders."""
    base = group.replace(".", "/")
    version_folders = {f"{base}/{artifact}/{version}/": artifact for artifact in artifacts}
    metadata_files = set()
    for artifact in artifacts:
        metadata = f"{base}/{artifact}/{METADATA}"
        metadata_files.add(metadata)
        metadata_files.update(f"{metadata}.{suffix}" for suffix in CHECKSUMS)
    names = {artifact: [] for artifact in artifacts}
    strays = []
    for path in list_files(directory):
        folder, _, name = path.rpartition("/")
        artifact = version_folders.get(folder + "/")
        if artifact is not None:
            names[artifact].append(name)
        elif path not in metadata_files:
            strays.append(path)
    plans = []
    problems = []
    for artifact in artifacts:
        folder = f"{base}/{artifact}/{version}"
        if not os.path.isdir(os.path.join(directory, folder)):
            problems.append(f"the version folder {folder} does not exist")
            continue
        if not names[artifact]:
            problems.append(f"the version folder {folder} holds no file")
            continue
        metadata = f"{base}/{artifact}/{METADATA}"
        if not os.path.isfile(os.path.join(directory, metadata)):
            problems.append(f"{metadata} does not exist")
        ordered, orphans = upload_order(names[artifact])
        strays.extend(f"{folder}/{name}" for name in orphans)
        plans.append(ArtifactPlan(artifact, [f"{folder}/{name}" for name in ordered], metadata))
    problems.extend(f"{path} is not part of a listed artifact at {version}" for path in sorted(strays))
    if problems:
        raise PublishError("Nothing was sent: " + "; ".join(problems))
    return plans


def same_content(path, local, remote):
    """Tell whether the registry's file equals the staged one; checksum files compare by value."""
    if checksum_suffix(path):
        def value(content):
            words = content.decode("ascii", "replace").split()
            return words[0].lower() if words else ""

        return value(local) == value(remote) != ""
    return sha256(local) == sha256(remote)


def metadata_versions(content):
    """Return the versions that a maven-metadata.xml lists."""
    root = ElementTree.fromstring(content)
    namespace = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""
    return [
        element.text.strip()
        for element in root.iter(namespace + "version")
        if element.text and element.text.strip()
    ]


def merge_metadata(existing, version, now):
    """Merge a version into the registry's maven-metadata.xml.

    Return (content, versions): content is None when the registry's file already lists the
    version with <latest> and <release> at the highest version, and versions is the list
    after the merge, ordered by version_key.
    """
    root = ElementTree.fromstring(existing)
    namespace = ""
    if root.tag.startswith("{"):
        namespace = root.tag[: root.tag.index("}") + 1]
        ElementTree.register_namespace("", namespace[1:-1])

    def child(parent, name, before=None):
        element = parent.find(namespace + name)
        if element is None:
            element = ElementTree.Element(namespace + name)
            anchor = parent.find(namespace + before) if before else None
            if anchor is None:
                parent.append(element)
            else:
                parent.insert(list(parent).index(anchor), element)
        return element

    versioning = child(root, "versioning")
    versions_element = child(versioning, "versions")
    versions = [
        element.text.strip()
        for element in versions_element.findall(namespace + "version")
        if element.text and element.text.strip()
    ]
    highest = max(versions + [version], key=version_key)
    merged = sorted(set(versions + [version]), key=version_key)

    def text(name):
        element = versioning.find(namespace + name)
        return element.text.strip() if element is not None and element.text else ""

    if version in versions and text("latest") == highest and text("release") == highest:
        return None, merged
    if version not in versions:
        ElementTree.SubElement(versions_element, namespace + "version").text = version
    child(versioning, "latest", before="versions").text = highest
    child(versioning, "release", before="versions").text = highest
    child(versioning, "lastUpdated").text = now.strftime("%Y%m%d%H%M%S")
    ElementTree.indent(root, space="  ")
    body = ElementTree.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n").encode("utf-8"), merged


def publish(directory, group, version, artifacts, registry, dry_run, now, report, out=print):
    """Plan, read the registry for every file, then upload what is missing, in order.

    Every read happens before the first PUT, so a refusal sends nothing. A dry run stops
    after the reads.
    """
    plans = plan(directory, group, version, artifacts)
    pending = []
    refusals = []
    first = WOULD_UPLOAD if dry_run else NOT_SENT
    for artifact_plan in plans:
        for path in artifact_plan.files:
            with open(os.path.join(directory, path), "rb") as file:
                content = file.read()
            remote = registry.read(path)
            if remote is None:
                pending.append((path, content, report.add(path, sha256(content), first)))
            elif same_content(path, content, remote):
                report.add(path, sha256(content), ALREADY_THERE)
            else:
                report.add(path, sha256(content), "different in the registry")
                refusals.append(path)
        path = artifact_plan.metadata
        remote = registry.read(path)
        if remote is None:
            with open(os.path.join(directory, path), "rb") as file:
                content = file.read()
            versions = sorted(set(metadata_versions(content)), key=version_key)
            if version not in versions:
                raise PublishError(f"The staged {path} does not list {version}")
        else:
            content, versions = merge_metadata(remote, version, now)
        out(f"Versions of {group}:{artifact_plan.artifact} after this release: {', '.join(versions)}")
        if content is None:
            report.add(path, sha256(remote), ALREADY_THERE)
            for suffix, checksum in checksum_files(remote):
                checksum_path = f"{path}.{suffix}"
                held = registry.read(checksum_path)
                if held is not None and same_content(checksum_path, checksum, held):
                    report.add(checksum_path, sha256(checksum), ALREADY_THERE)
                else:
                    pending.append((checksum_path, checksum, report.add(checksum_path, sha256(checksum), first)))
            continue
        pending.append((path, content, report.add(path, sha256(content), first)))
        for suffix, checksum in checksum_files(content):
            pending.append((f"{path}.{suffix}", checksum, report.add(f"{path}.{suffix}", sha256(checksum), first)))
    if refusals:
        raise PublishError(
            "The registry holds another content for "
            + ", ".join(refusals)
            + ": nothing was sent, and nothing is ever written over"
        )
    if dry_run:
        return
    for path, content, row in pending:
        registry.write(path, content)
        row[2] = UPLOADED


def settings(environ):
    """Read and check the inputs from the environment."""
    values = {name: environ.get(name, "").strip() for name in
              ("DIRECTORY", "REGISTRY", "GROUP", "VERSION", "ARTIFACTS", "DRY_RUN", "ACTOR")}
    problems = []
    if not values["DIRECTORY"] or not os.path.isdir(values["DIRECTORY"]):
        problems.append("directory must be an existing directory")
    if not REGISTRY_PATTERN.match(values["REGISTRY"]):
        problems.append("registry must be an https URL")
    if not GROUP_PATTERN.match(values["GROUP"]):
        problems.append("group must be a Maven group id")
    if not VERSION_PATTERN.match(values["VERSION"]):
        problems.append("version must be a Maven version")
    artifacts = values["ARTIFACTS"].split()
    if not artifacts:
        problems.append("artifacts must name at least one artifact id")
    for artifact in artifacts:
        if not ARTIFACT_PATTERN.match(artifact):
            problems.append(f"artifacts holds {artifact!r}, which is not an artifact id")
    if len(set(artifacts)) != len(artifacts):
        problems.append("artifacts names an artifact more than once")
    if values["DRY_RUN"] not in ("true", "false"):
        problems.append("dry-run must be true or false")
    if not environ.get("TOKEN"):
        problems.append("token is empty")
    if not values["ACTOR"]:
        problems.append("the actor is empty")
    if problems:
        raise PublishError("; ".join(problems))
    values["ARTIFACTS"] = artifacts
    values["DRY_RUN"] = values["DRY_RUN"] == "true"
    return values


def run(environ, transport=None, now=None, sleep=time.sleep, out=print):
    """Run the upload that the environment describes and return the exit code."""
    report = Report()
    heading = ""
    try:
        values = settings(environ)
        if transport is None:
            transport = UrllibTransport(values["ACTOR"], environ["TOKEN"])
        registry = Registry(values["REGISTRY"], transport, sleep=sleep)
        coordinates = f"{values['GROUP']}:{' '.join(values['ARTIFACTS'])}:{values['VERSION']}"
        heading = ("Dry run of the upload of " if values["DRY_RUN"] else "Upload of ") + coordinates
        out(heading + " to " + registry.url(""))
        publish(
            values["DIRECTORY"],
            values["GROUP"],
            values["VERSION"],
            values["ARTIFACTS"],
            registry,
            values["DRY_RUN"],
            now or datetime.datetime.now(datetime.timezone.utc),
            report,
            out,
        )
        code = 0
    except PublishError as error:
        out(f"::error::{error}")
        code = 1
    table = report.markdown() if report.rows else ""
    if table:
        out(table)
    summary = environ.get("GITHUB_STEP_SUMMARY")
    if summary and (heading or table):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(f"{heading}\n\n{table}\n\n" if table else f"{heading}\n\n")
    return code


def main():
    """Entry point of the action."""
    return run(os.environ)


if __name__ == "__main__":
    sys.exit(main())
