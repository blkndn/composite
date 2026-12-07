"""Tests of publish_maven_repository against a fake registry and a temporary repository layout."""

import datetime
import hashlib
import http.client
import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ElementTree

import publish_maven_repository as subject

REGISTRY = "https://registry.example/owner/repo"
GROUP = "org.example"
VERSION = "5.10.0"
NOW = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
TOKEN = "secret-token-value"


def metadata(artifact, versions, latest=None, namespace=None):
    """Return a maven-metadata.xml that lists versions."""
    latest = latest or versions[-1]
    attribute = f' xmlns="{namespace}"' if namespace else ""
    listed = "".join(f"<version>{version}</version>" for version in versions)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><metadata{attribute}><groupId>{GROUP}</groupId>'
        f"<artifactId>{artifact}</artifactId><versioning><latest>{latest}</latest>"
        f"<release>{latest}</release><versions>{listed}</versions>"
        f"<lastUpdated>20250101000000</lastUpdated></versioning></metadata>"
    ).encode("utf-8")


def parse(content):
    """Return latest, release, versions and lastUpdated of a maven-metadata.xml."""
    root = ElementTree.fromstring(content)
    namespace = root.tag[: root.tag.index("}") + 1] if root.tag.startswith("{") else ""
    versioning = root.find(namespace + "versioning")
    return (
        versioning.findtext(namespace + "latest"),
        versioning.findtext(namespace + "release"),
        [element.text for element in versioning.iter(namespace + "version")],
        versioning.findtext(namespace + "lastUpdated"),
    )


class FakeRegistry:
    """A registry in memory that records every request and can answer with prepared failures."""

    def __init__(self, files=None):
        self.files = dict(files or {})
        self.calls = []
        self.failures = {}

    def __call__(self, method, url, body=None):
        self.calls.append((method, url))
        queue = self.failures.get((method, url))
        if queue:
            failure = queue.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure, b""
        if method == "GET":
            return (200, self.files[url]) if url in self.files else (404, b"")
        if method == "PUT":
            self.files[url] = body
            return 201, b""
        return 405, b""

    def puts(self):
        return [url[len(REGISTRY) + 1:] for method, url in self.calls if method == "PUT"]


class Layout:
    """A staged Maven repository in a temporary directory."""

    def __init__(self, test):
        self.root = tempfile.mkdtemp()
        test.addCleanup(shutil.rmtree, self.root)

    def write(self, path, content):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as file:
            file.write(content)

    def artifact(self, artifact, version=VERSION, classifiers=("",), versions=None):
        folder = f"org/example/{artifact}/{version}"
        files = [f"{artifact}-{version}.pom", f"{artifact}-{version}.module"]
        files += [f"{artifact}-{version}{classifier}.jar" for classifier in classifiers]
        for name in files:
            content = f"{name} content".encode("utf-8")
            self.write(f"{folder}/{name}", content)
            for algorithm in subject.CHECKSUMS:
                self.write(f"{folder}/{name}.{algorithm}", hashlib.new(algorithm, content).hexdigest().encode())
        staged = metadata(artifact, versions or [version])
        self.write(f"org/example/{artifact}/maven-metadata.xml", staged)
        for algorithm in subject.CHECKSUMS:
            self.write(
                f"org/example/{artifact}/maven-metadata.xml.{algorithm}",
                hashlib.new(algorithm, staged).hexdigest().encode(),
            )

    def read(self, path):
        with open(os.path.join(self.root, path), "rb") as file:
            return file.read()


def with_checksums(name):
    return [name] + [f"{name}.{algorithm}" for algorithm in subject.CHECKSUMS]


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.layout = Layout(self)
        self.fake = FakeRegistry()
        self.sleeps = []
        self.registry = subject.Registry(REGISTRY, self.fake, sleep=self.sleeps.append)
        self.lines = []

    def publish(self, artifacts, dry_run=False):
        report = subject.Report()
        subject.publish(
            self.layout.root, GROUP, VERSION, artifacts, self.registry, dry_run, NOW, report, self.lines.append
        )
        return report

    def url(self, path):
        return f"{REGISTRY}/{path}"

    def test_the_plan_puts_jars_first_then_the_module_then_the_pom(self):
        self.layout.artifact("lib", classifiers=("", "-sources"))

        plans = subject.plan(self.layout.root, GROUP, VERSION, ["lib"])

        folder = "org/example/lib/5.10.0/"
        expected = []
        for name in ("lib-5.10.0-sources.jar", "lib-5.10.0.jar", "lib-5.10.0.module", "lib-5.10.0.pom"):
            expected += [folder + path for path in with_checksums(name)]
        self.assertEqual(expected, plans[0].files)
        self.assertEqual("org/example/lib/maven-metadata.xml", plans[0].metadata)

    def test_an_empty_registry_receives_every_artifact_in_order_then_its_metadata(self):
        self.layout.artifact("core")
        self.layout.artifact("bom", classifiers=())

        self.publish(["core", "bom"])

        core = "org/example/core/5.10.0/"
        bom = "org/example/bom/5.10.0/"
        expected = []
        for name in ("core-5.10.0.jar", "core-5.10.0.module", "core-5.10.0.pom"):
            expected += [core + path for path in with_checksums(name)]
        expected += with_checksums("org/example/core/maven-metadata.xml")
        for name in ("bom-5.10.0.module", "bom-5.10.0.pom"):
            expected += [bom + path for path in with_checksums(name)]
        expected += with_checksums("org/example/bom/maven-metadata.xml")
        self.assertEqual(expected, self.fake.puts())
        staged = self.layout.read("org/example/core/maven-metadata.xml")
        self.assertEqual(staged, self.fake.files[self.url("org/example/core/maven-metadata.xml")])
        self.assertEqual(
            hashlib.sha512(staged).hexdigest().encode(),
            self.fake.files[self.url("org/example/core/maven-metadata.xml.sha512")],
        )

    def test_every_read_happens_before_the_first_upload(self):
        self.layout.artifact("core")
        self.layout.artifact("bom", classifiers=())

        self.publish(["core", "bom"])

        methods = [method for method, _ in self.fake.calls]
        first_put = methods.index("PUT")
        self.assertNotIn("GET", methods[first_put:])

    def test_a_file_already_there_with_the_same_content_is_skipped(self):
        self.layout.artifact("core")
        jar = "org/example/core/5.10.0/core-5.10.0.jar"
        self.fake.files[self.url(jar)] = self.layout.read(jar)

        report = self.publish(["core"])

        self.assertNotIn(jar, self.fake.puts())
        self.assertIn([jar, hashlib.sha256(self.layout.read(jar)).hexdigest(), "already there"], report.rows)

    def test_a_checksum_file_is_compared_by_its_value(self):
        self.layout.artifact("core")
        sha1 = "org/example/core/5.10.0/core-5.10.0.jar.sha1"
        self.fake.files[self.url(sha1)] = self.layout.read(sha1).upper() + b"  core-5.10.0.jar\n"

        self.publish(["core"])

        self.assertNotIn(sha1, self.fake.puts())

    def test_a_file_with_another_content_refuses_the_run_and_sends_nothing(self):
        self.layout.artifact("core")
        self.layout.artifact("bom", classifiers=())
        pom = "org/example/bom/5.10.0/bom-5.10.0.pom"
        self.fake.files[self.url(pom)] = b"another pom"

        with self.assertRaisesRegex(subject.PublishError, "another content for org/example/bom/5.10.0/bom-5.10.0.pom"):
            self.publish(["core", "bom"])

        self.assertEqual([], self.fake.puts())
        self.assertEqual(b"another pom", self.fake.files[self.url(pom)])

    def test_a_stray_file_refuses_the_run_before_any_request(self):
        self.layout.artifact("core")
        self.layout.write("org/example/core/5.9.0/core-5.9.0.pom", b"old")
        self.layout.write("org/example/other/5.10.0/other-5.10.0.pom", b"other")
        self.layout.write("org/example/core/5.10.0/nested/file.txt", b"nested")
        self.layout.write("org/example/core/5.10.0/lonely.asc.sha1", b"abc")

        with self.assertRaises(subject.PublishError) as raised:
            self.publish(["core"])

        message = str(raised.exception)
        for path in (
            "org/example/core/5.9.0/core-5.9.0.pom",
            "org/example/other/5.10.0/other-5.10.0.pom",
            "org/example/core/5.10.0/nested/file.txt",
            "org/example/core/5.10.0/lonely.asc.sha1",
        ):
            self.assertIn(path, message)
        self.assertEqual([], self.fake.calls)

    def test_a_missing_version_folder_refuses_the_run_before_any_request(self):
        self.layout.artifact("core")

        with self.assertRaisesRegex(subject.PublishError, "org/example/bom/5.10.0 does not exist"):
            self.publish(["core", "bom"])

        self.assertEqual([], self.fake.calls)

    def test_a_missing_staged_metadata_refuses_the_run_before_any_request(self):
        self.layout.artifact("core")
        os.remove(os.path.join(self.layout.root, "org/example/core/maven-metadata.xml"))

        with self.assertRaisesRegex(subject.PublishError, "maven-metadata.xml does not exist"):
            self.publish(["core"])

        self.assertEqual([], self.fake.calls)

    def test_the_registry_metadata_receives_the_new_version_as_latest_and_release(self):
        self.layout.artifact("core")
        path = "org/example/core/maven-metadata.xml"
        self.fake.files[self.url(path)] = metadata("core", ["5.8.0", "5.9.0"])

        self.publish(["core"])

        uploaded = self.fake.files[self.url(path)]
        self.assertEqual(("5.10.0", "5.10.0", ["5.8.0", "5.9.0", "5.10.0"], "20260102030405"), parse(uploaded))
        self.assertEqual(hashlib.md5(uploaded).hexdigest().encode(), self.fake.files[self.url(path + ".md5")])
        self.assertIn("Versions of org.example:core after this release: 5.8.0, 5.9.0, 5.10.0", self.lines)

    def test_an_older_version_keeps_the_highest_as_latest(self):
        merged, versions = subject.merge_metadata(metadata("core", ["5.10.0"]), "5.9.0", NOW)

        self.assertEqual(("5.10.0", "5.10.0", ["5.10.0", "5.9.0"], "20260102030405"), parse(merged))
        self.assertEqual(["5.9.0", "5.10.0"], versions)

    def test_a_listed_version_is_not_repeated(self):
        merged, versions = subject.merge_metadata(metadata("core", ["5.9.0", "5.10.0"], latest="5.9.0"), "5.10.0", NOW)

        self.assertEqual(("5.10.0", "5.10.0", ["5.9.0", "5.10.0"], "20260102030405"), parse(merged))

    def test_metadata_that_already_lists_the_version_as_latest_is_left_alone(self):
        self.layout.artifact("core")
        path = "org/example/core/maven-metadata.xml"
        existing = metadata("core", ["5.9.0", "5.10.0"])
        self.fake.files[self.url(path)] = existing

        report = self.publish(["core"])

        self.assertNotIn(path, self.fake.puts())
        self.assertIn([path, hashlib.sha256(existing).hexdigest(), "already there"], report.rows)

    def test_a_rerun_repairs_the_checksum_files_of_the_metadata_after_a_failed_upload(self):
        self.layout.artifact("core")
        path = "org/example/core/maven-metadata.xml"
        old = metadata("core", ["5.9.0"])
        self.fake.files[self.url(path)] = old
        for algorithm in ("sha1", "sha256", "sha512"):
            self.fake.files[self.url(f"{path}.{algorithm}")] = hashlib.new(algorithm, old).hexdigest().encode()
        self.fake.failures[("PUT", self.url(path + ".md5"))] = [400]

        with self.assertRaisesRegex(subject.PublishError, "HTTP 400"):
            self.publish(["core"])
        self.assertNotIn(self.url(path + ".md5"), self.fake.files)
        self.assertEqual(hashlib.sha1(old).hexdigest().encode(), self.fake.files[self.url(path + ".sha1")])
        self.fake.calls.clear()

        self.publish(["core"])

        current = self.fake.files[self.url(path)]
        self.assertEqual(("5.10.0", "5.10.0", ["5.9.0", "5.10.0"], "20260102030405"), parse(current))
        self.assertNotIn(path, self.fake.puts())
        for algorithm in subject.CHECKSUMS:
            self.assertEqual(
                hashlib.new(algorithm, current).hexdigest().encode(),
                self.fake.files[self.url(f"{path}.{algorithm}")],
            )

    def test_checksum_files_the_registry_lacks_for_its_metadata_are_uploaded_once(self):
        self.layout.artifact("core")
        path = "org/example/core/maven-metadata.xml"
        existing = metadata("core", ["5.9.0", "5.10.0"])
        self.fake.files[self.url(path)] = existing
        expected = [f"{path}.{algorithm}" for algorithm in subject.CHECKSUMS]

        report = self.publish(["core"], dry_run=True)
        self.assertEqual([], self.fake.puts())
        self.assertEqual(["would upload"] * 4, [row[2] for row in report.rows if row[0] in expected])

        self.publish(["core"])
        self.assertEqual(expected, [put for put in self.fake.puts() if put.startswith(path)])
        for algorithm in subject.CHECKSUMS:
            self.assertEqual(
                hashlib.new(algorithm, existing).hexdigest().encode(),
                self.fake.files[self.url(f"{path}.{algorithm}")],
            )
        self.fake.calls.clear()

        report = self.publish(["core"])
        self.assertEqual([], self.fake.puts())
        self.assertEqual(["already there"] * 4, [row[2] for row in report.rows if row[0] in expected])

    def test_metadata_without_versioning_or_with_a_namespace_is_merged(self):
        bare = b'<?xml version="1.0"?><metadata><groupId>org.example</groupId><artifactId>core</artifactId></metadata>'
        merged, _ = subject.merge_metadata(bare, "1.0.0", NOW)
        self.assertEqual(("1.0.0", "1.0.0", ["1.0.0"], "20260102030405"), parse(merged))

        namespaced = metadata("core", ["1.0.0"], namespace="http://maven.apache.org/METADATA/1.1.0")
        merged, _ = subject.merge_metadata(namespaced, "1.1.0", NOW)
        self.assertEqual(("1.1.0", "1.1.0", ["1.0.0", "1.1.0"], "20260102030405"), parse(merged))

    def test_versions_are_ordered_by_their_numbers(self):
        ordered = sorted(["5.10.0", "5.9.0", "10.0.0", "5.9.1", "5.10.0-rc1"], key=subject.version_key)

        self.assertEqual(["5.9.0", "5.9.1", "5.10.0-rc1", "5.10.0", "10.0.0"], ordered)

    def test_a_dry_run_sends_no_upload_and_lists_what_would_be_uploaded(self):
        self.layout.artifact("core")
        self.fake.files[self.url("org/example/core/maven-metadata.xml")] = metadata("core", ["5.9.0"])

        report = self.publish(["core"], dry_run=True)

        self.assertEqual([], self.fake.puts())
        self.assertEqual({"would upload"}, {row[2] for row in report.rows})
        self.assertIn("Versions of org.example:core after this release: 5.9.0, 5.10.0", self.lines)

    def test_a_dry_run_still_refuses_another_content(self):
        self.layout.artifact("core")
        jar = "org/example/core/5.10.0/core-5.10.0.jar"
        self.fake.files[self.url(jar)] = b"changed"

        with self.assertRaises(subject.PublishError):
            self.publish(["core"], dry_run=True)

        self.assertEqual([], self.fake.puts())

    def test_a_dry_run_still_refuses_a_stray_file(self):
        self.layout.artifact("core")
        self.layout.write("stray.txt", b"stray")

        with self.assertRaisesRegex(subject.PublishError, "stray.txt"):
            self.publish(["core"], dry_run=True)

        self.assertEqual([], self.fake.calls)


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRegistry()
        self.sleeps = []
        self.registry = subject.Registry(REGISTRY, self.fake, sleep=self.sleeps.append)

    def test_server_errors_and_connection_errors_are_retried(self):
        url = f"{REGISTRY}/a/b.pom"
        self.fake.failures[("GET", url)] = [503, ConnectionResetError(), 502]

        self.assertIsNone(self.registry.read("a/b.pom"))

        self.assertEqual(4, len(self.fake.calls))
        self.assertEqual([2, 4, 8], self.sleeps)

    def test_retries_end_with_a_failure(self):
        url = f"{REGISTRY}/a/b.pom"
        self.fake.failures[("PUT", url)] = [500, 500, 500, 500]

        with self.assertRaisesRegex(subject.PublishError, "failed 4 times, last with HTTP 500"):
            self.registry.write("a/b.pom", b"pom")

    def test_a_dropped_connection_reported_by_http_client_is_retried_then_fails_clearly(self):
        def dropping(method, url, body=None):
            self.fake.calls.append((method, url))
            raise http.client.BadStatusLine("")

        registry = subject.Registry(REGISTRY, dropping, sleep=self.sleeps.append)

        with self.assertRaisesRegex(subject.PublishError, r"failed 4 times, last with connection error \(BadStatusLine\)"):
            registry.read("a/b.pom")

        self.assertEqual(4, len(self.fake.calls))

    def test_a_client_error_fails_at_once(self):
        url = f"{REGISTRY}/a/b.pom"
        self.fake.failures[("GET", url)] = [403]

        with self.assertRaisesRegex(subject.PublishError, "HTTP 403"):
            self.registry.read("a/b.pom")

        self.assertEqual(1, len(self.fake.calls))
        self.assertEqual([], self.sleeps)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.layout = Layout(self)
        self.layout.artifact("core")
        handle, self.summary = tempfile.mkstemp(suffix=".md")
        os.close(handle)
        self.addCleanup(os.remove, self.summary)
        self.lines = []

    def environ(self, **changes):
        environ = {
            "DIRECTORY": self.layout.root,
            "REGISTRY": REGISTRY + "/",
            "GROUP": GROUP,
            "VERSION": VERSION,
            "ARTIFACTS": "core\n",
            "DRY_RUN": "false",
            "TOKEN": TOKEN,
            "ACTOR": "someone",
            "GITHUB_STEP_SUMMARY": self.summary,
        }
        environ.update(changes)
        return environ

    def read_summary(self):
        with open(self.summary, encoding="utf-8") as file:
            return file.read()

    def test_a_run_writes_the_table_to_the_summary_and_to_the_output(self):
        fake = FakeRegistry()

        code = subject.run(self.environ(), transport=fake, now=NOW, sleep=lambda _: None, out=self.lines.append)

        self.assertEqual(0, code)
        summary = self.read_summary()
        jar = self.layout.read("org/example/core/5.10.0/core-5.10.0.jar")
        self.assertIn(f"| `org/example/core/5.10.0/core-5.10.0.jar` | `{hashlib.sha256(jar).hexdigest()}` | uploaded |", summary)
        self.assertIn("| File | SHA-256 | Result |", "\n".join(self.lines))
        self.assertTrue(all(url.startswith(REGISTRY + "/org/") for _, url in fake.calls))

    def test_the_token_never_reaches_the_output_or_the_summary(self):
        fake = FakeRegistry()
        fake.failures[("GET", f"{REGISTRY}/org/example/core/5.10.0/core-5.10.0.jar")] = [401]

        code = subject.run(self.environ(), transport=fake, now=NOW, sleep=lambda _: None, out=self.lines.append)

        self.assertEqual(1, code)
        self.assertNotIn(TOKEN, "\n".join(self.lines) + self.read_summary())

    def test_invalid_inputs_fail_before_any_request(self):
        fake = FakeRegistry()

        code = subject.run(
            self.environ(REGISTRY="http://registry.example", DRY_RUN="maybe", ARTIFACTS="core core", TOKEN=""),
            transport=fake,
            out=self.lines.append,
        )

        self.assertEqual(1, code)
        self.assertEqual([], fake.calls)
        message = "\n".join(self.lines)
        for problem in ("registry must be an https URL", "dry-run must be true or false", "more than once", "token is empty"):
            self.assertIn(problem, message)

    def test_the_transport_raises_an_incomplete_read_as_a_connection_error(self):
        transport = subject.UrllibTransport("someone", TOKEN)

        def opener(request, timeout):
            raise http.client.IncompleteRead(b"partial", 10)

        original = subject.urllib.request.urlopen
        subject.urllib.request.urlopen = opener
        try:
            with self.assertRaises(ConnectionError) as raised:
                transport("GET", REGISTRY + "/a.pom")
        finally:
            subject.urllib.request.urlopen = original

        self.assertEqual("IncompleteRead", str(raised.exception))

    def test_the_transport_sends_the_credentials_only_to_the_requested_host(self):
        transport = subject.UrllibTransport("someone", TOKEN)
        captured = []

        def opener(request, timeout):
            captured.append(request)
            raise OSError("offline")

        original = subject.urllib.request.urlopen
        subject.urllib.request.urlopen = opener
        try:
            with self.assertRaises(OSError):
                transport("GET", REGISTRY + "/a.pom")
        finally:
            subject.urllib.request.urlopen = original

        request = captured[0]
        self.assertNotIn("Authorization", request.headers)
        self.assertTrue(request.unredirected_hdrs["Authorization"].startswith("Basic "))


if __name__ == "__main__":
    unittest.main()
