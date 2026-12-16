from asyncio import gather
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import ssl
import stat
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, mock
from urllib.parse import urlencode
from zipfile import ZipFile, ZipInfo

from downloads import PublicHTTPSConnection, download_zip, https_url, inspect_zip, open_https
from github_auth import DEVICE_URL, GitHubAuth, is_client_id, oauth_post
from main import Plugin, install_type, installed_plugins
from phone_input import PhoneInput
from releases import latest_release, release_status, repository_from_url, version_key


def package_zip(path, name="Test Plugin", version="1.10.0", extra=None, built=True):
    with ZipFile(path, "w") as archive:
        archive.writestr("Test/plugin.json", json.dumps({"name": name, "flags": []}))
        archive.writestr("Test/package.json", json.dumps({"version": version}))
        if built:
            archive.writestr("Test/dist/index.js", "export default () => ({});")
        if extra:
            archive.writestr(extra, "extra")


def asset(name):
    return {"state": "uploaded", "name": name, "browser_download_url": f"https://example.com/{name}"}


def fake_release(assets):
    payload = json.dumps({"draft": False, "prerelease": False, "name": "Test release", "tag_name": "v1.10.0",
                          "body": "Test notes", "published_at": "2026-10-01T00:00:00Z", "assets": assets}).encode()

    @contextmanager
    def response(*_args):
        stream = BytesIO(payload)
        stream.status = 200
        stream.getheader = {}.get
        yield stream

    return response


class ReleaseTests(TestCase):
    def test_anonymous_quota_headers_are_read_even_without_a_release(self):
        response = mock.MagicMock(status=404)
        response.__enter__.return_value = response
        response.getheader.side_effect = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "123456"}.get
        quota = {}
        with mock.patch("releases.open_https", return_value=response) as request:
            self.assertEqual(latest_release("owner/repo", "Test", rate_limit=quota), {"error": "releaseNotFound"})
            request.assert_called_once()
        self.assertEqual(quota, {"remaining": 0, "reset_at": 123456, "retry_after": None})

    def test_release_not_found_checks_whether_the_repository_is_accessible(self):
        for status, expected in ((200, "releaseNoStable"), (404, "releaseRepositoryUnavailable"),
                                 (410, "releaseRepositoryUnavailable"), (503, "releaseNotFound")):
            with self.subTest(status=status):
                responses = []
                for index, code in enumerate((404, status)):
                    response = mock.MagicMock(status=code)
                    response.__enter__.return_value = response
                    response.getheader.side_effect = {"X-RateLimit-Remaining": str(20 - index)}.get
                    responses.append(response)
                quota = {}
                with mock.patch("releases.open_https", side_effect=responses) as request:
                    self.assertEqual(latest_release("owner/repo", "Test", rate_limit=quota), {"error": expected})
                    self.assertEqual([call.args[0] for call in request.call_args_list], [
                        "https://api.github.com/repos/owner/repo/releases/latest", "https://api.github.com/repos/owner/repo",
                    ])
                self.assertEqual(quota["remaining"], 19)
                self.assertEqual(quota["extra_requests"], 1)

    def test_secondary_limit_is_distinct_from_a_forbidden_repo(self):
        response = mock.MagicMock(status=403)
        response.__enter__.return_value = response
        response.getheader.side_effect = {"X-RateLimit-Remaining": "20"}.get
        response.read.side_effect = [b'{"message":"You have exceeded a secondary rate limit."}', b'{}']
        with mock.patch("releases.open_https", return_value=response):
            self.assertEqual(latest_release("owner/repo", "Test"), {"error": "releaseRateLimit"})
            self.assertEqual(latest_release("owner/repo", "Test"), {"error": "releaseHttpError", "http_status": 403})

    def test_release_checks_use_bearer_token_and_report_invalid_login(self):
        response = mock.MagicMock(status=401)
        response.__enter__.return_value = response
        with mock.patch("releases.open_https", return_value=response) as request:
            self.assertEqual(latest_release("owner/repo", "Test", token="gho_test"),
                             {"error": "releaseAuthExpired"})
            url, headers = request.call_args.args
            self.assertEqual(url, "https://api.github.com/repos/owner/repo/releases/latest")
            self.assertEqual(headers["Authorization"], "Bearer gho_test")

    def test_repository_inputs(self):
        self.assertEqual(repository_from_url(" github.com/Owner/Repo.git "), "owner/repo")
        self.assertEqual(repository_from_url("git@github.com:Owner/Repo.git"), "owner/repo")
        self.assertEqual(repository_from_url("https://github.com/Owner/Repo/releases/tag/v1.0.0"), "owner/repo")
        for value in ("https://evil.example/one/two", "https://github.com@evil.example/one/two",
                      "https://github.com/owner/..", "https://github.com/owner/repo/issues"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                repository_from_url(value)

    def test_installed_plugins_expose_only_valid_github_repository_hints(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            examples = (
                ({"repository": "git@github.com:Owner/Repo.git", "version": "1.0.0"}, {}, "owner/repo"),
                ({"repository": {"type": "git", "url": "git+https://github.com/Owner/Other.git"}}, {}, "owner/other"),
                ({"repository": "git+ssh://git@github.com/Owner/Ssh.git"}, {}, "owner/ssh"),
                ({}, {"repository": "github:Owner/Fallback"}, "owner/fallback"),
                ({"repository": "https://gitlab.com/owner/repo"}, {}, None),
                ({"repository": "https://github.com@elsewhere.example/owner/repo"}, {}, None),
                ({"repository": {"url": 123}}, {}, None),
                ({}, {}, None),
            )
            for index, (package, manifest, _) in enumerate(examples):
                folder = root / f"plugin-{index}"
                folder.mkdir()
                (folder / "plugin.json").write_text(json.dumps({**manifest, "name": folder.name}))
                (folder / "package.json").write_text(json.dumps(package))

            actual = installed_plugins(root)
            self.assertEqual([item["repository"] for item in actual],
                             [f"https://github.com/{repo}" if repo else None for _, _, repo in examples])
            self.assertEqual([item["version"] for item in actual], ["1.0.0"] + [""] * (len(examples) - 1))

    def test_semver(self):
        self.assertGreater(version_key("v1.10.0"), version_key("1.9.0"))
        self.assertGreater(version_key("1.0.0-zh-cn.25"), version_key("1.0.0-zh-cn.9"))
        self.assertGreater(version_key("1.0.0"), version_key("1.0.0-rc.25"))
        self.assertEqual(version_key("v1.0.0+newbuild"), version_key("1.0.0"))
        self.assertIsNone(version_key("nightly"))

    def test_status_does_not_use_timestamps(self):
        release = {"tag": "v1.10.0", "published_at": "2000-01-01", "asset": asset("Test.zip")}
        self.assertEqual(release_status("1.9.0", release), "update")
        self.assertEqual(release_status("1.10.0", release), "current")
        self.assertEqual(release_status("2.0.0", release), "current")
        self.assertEqual(release_status("dev", release), "unknown")
        self.assertEqual(release_status(None, release), "missing")

    def test_asset_is_selected_only_when_unambiguous(self):
        for assets, expected in (([asset("Test.zip"), asset("Other.zip")], "Test.zip"),
                                 ([asset("Test-v1.10.0.zip")], "Test-v1.10.0.zip"),
                                 ([asset("One.zip"), asset("Two.zip")], None), ([asset("note.txt")], None)):
            with self.subTest(expected=expected), mock.patch("releases.open_https", fake_release(assets)):
                release = latest_release("owner/repo", "Test")
                self.assertEqual((release["asset"] or {}).get("name"), expected)
                self.assertEqual(release["notes"], "Test notes")


class ZipTests(TestCase):
    def test_decky_zip_and_update_validation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "test.zip"
            package_zip(archive)
            candidate = inspect_zip(archive)
            installed = [{"folder": "Test", "name": "Test Plugin", "version": "1.9.0"}]
            self.assertEqual(candidate, {"folder": "Test", "name": "Test Plugin", "version": "1.10.0", "root": False})
            self.assertEqual(install_type(candidate, installed, root, "Test Plugin", "v1.10.0"), 2)
            with self.assertRaisesRegex(ValueError, "插件名"):
                install_type(candidate, installed, root, "Other Plugin", "v1.10.0")
            with self.assertRaisesRegex(ValueError, "标签"):
                install_type(candidate, installed, root, "Test Plugin", "v1.11.0")
            with self.assertRaisesRegex(ValueError, "本地插件"):
                install_type(candidate, [], root, "Test Plugin", "v1.10.0")
            self.assertEqual(install_type({**candidate, "version": "1.0.0"}, installed, root), 3)
            (root / "Test").mkdir()
            with self.assertRaisesRegex(ValueError, "冲突"):
                install_type(candidate, [], root)

    def test_rejects_unbuilt_zip_and_unsafe_archive_layouts(self):
        symlink = ZipInfo("Test/link")
        symlink.create_system = 3
        symlink.external_attr = stat.S_IFLNK << 16
        with TemporaryDirectory() as directory:
            archive = Path(directory) / "test.zip"
            for extra, built in ((None, False), ("Other/plugin.json", True), ("Test/../outside", True),
                                 ("Test/dist/index.js/extra", True), (symlink, True)):
                with self.subTest(extra=extra, built=built), self.assertRaises(ValueError):
                    package_zip(archive, extra=extra, built=built)
                    inspect_zip(archive)

    def test_download_hash(self):
        payload = b"plugin zip bytes"

        @contextmanager
        def response(_url):
            stream = BytesIO(payload)
            stream.status = 200
            stream.getheader = lambda _: str(len(payload))
            yield stream

        with TemporaryDirectory() as directory, mock.patch("downloads.open_https", response):
            expected = sha256(payload).hexdigest()
            self.assertEqual(download_zip("https://example.com", Path(directory) / "valid.zip", f"sha256:{expected}"), expected)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                download_zip("https://example.com", Path(directory) / "invalid.zip", "sha256:incorrect")

    def test_retries_timeout_and_discards_partial_zip(self):
        payload = b"complete zip"
        broken = mock.Mock(status=200)
        broken.getheader.return_value = None
        broken.read1.side_effect = [b"an incomplete and longer first download", TimeoutError()]
        complete = mock.Mock(status=200)
        complete.getheader.return_value = str(len(payload))
        complete.read1.side_effect = [payload, b""]

        @contextmanager
        def response(stream):
            yield stream

        with TemporaryDirectory() as directory, mock.patch(
                "downloads.open_https", side_effect=[response(broken), response(complete)]) as fetch:
            path = Path(directory) / "release.zip"
            checksum = sha256(payload).hexdigest()
            self.assertEqual(download_zip("https://example.com/release.zip", path, f"sha256:{checksum}"), checksum)
            self.assertEqual(fetch.call_args_list, [mock.call("https://example.com/release.zip")] * 2)
            self.assertEqual(path.read_bytes(), payload)

    def test_download_reports_timeout_and_does_not_retry_invalid_certificate(self):
        for error, message, attempts in ((TimeoutError(), "下载超时", 2),
                                         (ssl.SSLCertVerificationError(), "证书", 1)):
            with self.subTest(message=message), TemporaryDirectory() as directory, mock.patch(
                    "downloads.open_https", side_effect=error) as fetch:
                with self.assertRaisesRegex(ValueError, message):
                    download_zip("https://example.com/release.zip", Path(directory) / "release.zip")
                self.assertEqual(fetch.call_count, attempts)

    def test_https_checks_transport_and_resolved_addresses(self):
        for url in ("http://example.com/x.zip", "file:///tmp/test.zip", "https://user@example.com/test.zip", "https://example.com:4242/test.zip"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                https_url(url)
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with mock.patch("downloads.socket.getaddrinfo", return_value=records), mock.patch("downloads.socket.create_connection") as dial:
            with self.assertRaisesRegex(ValueError, "局域网"):
                PublicHTTPSConnection("example.com").connect()
            dial.assert_not_called()

    def test_github_release_hosts_can_use_fake_ip_with_tls(self):
        for host in ("github.com", "api.github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"):
            records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.29", 443))]
            with self.subTest(host=host), mock.patch("downloads.socket.getaddrinfo", return_value=records), \
                    mock.patch("downloads.socket.create_connection") as dial:
                context = mock.Mock()
                connection = PublicHTTPSConnection(host, timeout=10, context=context)
                connection.connect()
                dial.assert_called_once_with(("198.18.0.29", 443), 10)
                context.wrap_socket.assert_called_once_with(dial.return_value, server_hostname=host)
                self.assertIs(connection.sock, context.wrap_socket.return_value)

    def test_fake_ip_exception_does_not_allow_other_hosts_or_private_addresses(self):
        for host, address in (("example.com", "198.18.0.29"), ("github.com.example.com", "198.18.0.29"),
                              ("198.18.0.29", "198.18.0.29"), ("github.com", "127.0.0.1"),
                              ("api.github.com", "192.168.0.1"), ("github.com", "169.254.169.254")):
            records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]
            with self.subTest(host=host, address=address), mock.patch("downloads.socket.getaddrinfo", return_value=records), \
                    mock.patch("downloads.socket.create_connection") as dial:
                with self.assertRaisesRegex(ValueError, "局域网"):
                    PublicHTTPSConnection(host).connect()
                dial.assert_not_called()

    def test_fake_ip_exception_is_not_carried_across_redirects(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.29", 443))]
        response = mock.MagicMock(status=302)
        response.__enter__.return_value = response
        response.getheader.return_value = "https://example.com/plugin.zip"
        with mock.patch("downloads.socket.getaddrinfo", return_value=records), \
                mock.patch("downloads.socket.create_connection") as dial, \
                mock.patch("downloads.ssl.create_default_context"), \
                mock.patch.object(PublicHTTPSConnection, "getresponse", return_value=response):
            with self.assertRaisesRegex(ValueError, "局域网"), open_https("https://github.com/plugin.zip"):
                self.fail("Redirect to another Fake-IP host must not be followed")
            dial.assert_called_once_with(("198.18.0.29", 443), 10)


    def test_https_drops_bearer_token_on_cross_host_redirect(self):
        redirect = mock.MagicMock(status=302)
        redirect.__enter__.return_value = redirect
        redirect.getheader.return_value = "https://example.com/release.zip"
        first = mock.Mock()
        first.getresponse.return_value = redirect
        final = mock.MagicMock(status=200)
        final.__enter__.return_value = final
        second = mock.Mock()
        second.getresponse.return_value = final
        with mock.patch("downloads.PublicHTTPSConnection", side_effect=[first, second]):
            with open_https("https://api.github.com/repos/owner/repo/releases/latest", {"Authorization": "Bearer gho_test"}):
                self.assertEqual(first.request.call_args.kwargs["headers"]["Authorization"], "Bearer gho_test")
                self.assertNotIn("Authorization", second.request.call_args.kwargs["headers"])


class GitHubAuthTests(IsolatedAsyncioTestCase):
    def test_build_configuration_rejects_oauth_secrets_and_tokens(self):
        self.assertTrue(is_client_id("Ov23" + "A" * 16))
        self.assertTrue(is_client_id("a" * 20))
        for value in ("a" * 40, "gho_" + "B" * 36, "github_pat_" + "B" * 50):
            with self.subTest(value=value):
                self.assertFalse(is_client_id(value))

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "settings" / "github-session.json"
        self.auth = GitHubAuth(self.path, "OauthClientId")
        self.device = {"device_code": "backend-only", "user_code": "ABCD-1234", "verification_uri": DEVICE_URL,
                       "interval": 5, "expires_in": 900}
        self.grant = {"access_token": "gho_test", "token_type": "bearer", "scope": ""}

    async def test_device_login_respects_poll_interval_and_persists_private_token(self):
        with mock.patch("github_auth.oauth_post", side_effect=[self.device, {"error": "slow_down"}, self.grant]) as request:
            started = await self.auth.start()
            self.assertEqual(set(started), {"status", "id", "code", "url", "retry_in"})
            self.assertEqual(started["code"], "ABCD-1234")
            self.assertEqual(started["url"], DEVICE_URL)
            self.assertEqual((await self.auth.poll(started["id"]))["status"], "waiting")
            request.assert_called_once_with("device/code", client_id="OauthClientId", scope="")
            self.auth.session["next_poll"] = 0
            self.assertEqual(await self.auth.poll(started["id"]), {"status": "waiting", "retry_in": 10})
            self.assertEqual((await self.auth.poll(started["id"]))["status"], "waiting")
            self.assertEqual(request.call_count, 2)
            self.auth.session["next_poll"] = 0
            self.assertEqual(await self.auth.poll(started["id"]), {"status": "connected"})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(GitHubAuth(self.path, "OauthClientId").token(), "gho_test")
        self.assertIsNone(GitHubAuth(self.path, "DifferentClientId").token())
        self.assertEqual(self.auth.status(), {"available": True, "connected": True})
        self.auth.sign_out()
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.auth.token())

    async def test_device_login_renews_after_restart_and_rotates_both_tokens(self):
        first = {**self.grant, "expires_in": 28800, "refresh_token": "ghr_first", "refresh_token_expires_in": 15897600}
        second = {**first, "access_token": "gho_second", "refresh_token": "ghr_second"}
        third = {**first, "access_token": "gho_third", "refresh_token": "ghr_third"}
        with mock.patch("github_auth.time.time", return_value=1000) as clock, \
                mock.patch("github_auth.oauth_post", side_effect=[self.device, first, second, third]) as request:
            login = await self.auth.start()
            self.auth.session["next_poll"] = 0
            self.assertEqual(await self.auth.poll(login["id"]), {"status": "connected"})
            self.assertEqual(await self.auth.token_for_check(), "gho_test")
            clock.return_value += 9 * 3600
            restarted = GitHubAuth(self.path, "OauthClientId")
            self.assertEqual(restarted.status(), {"available": True, "connected": True, "renewal": "pending"})
            self.assertEqual(await gather(restarted.token_for_check(), restarted.token_for_check()), ["gho_second"] * 2)
            self.assertEqual(request.call_count, 3)
            request.assert_called_with("oauth/access_token", client_id="OauthClientId", grant_type="refresh_token",
                                       refresh_token="ghr_first")
            clock.return_value += 28800 - 240
            self.assertEqual(await self.auth.token_for_check(), "gho_third")
            self.assertEqual(request.call_args.kwargs["refresh_token"], "ghr_second")
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.auth.sign_out()
            self.assertIsNone(await restarted.token_for_check())

    async def test_refresh_expiry_rejection_and_legacy_sessions_require_sign_in(self):
        with mock.patch("github_auth.time.time", return_value=1000) as clock, \
                mock.patch("github_auth.oauth_post", return_value={"error": "bad_refresh_token"}) as request:
            self.auth._store("gho_test", 10, "ghr_first", 20)
            clock.return_value += 21
            self.assertIsNone(await self.auth.token_for_check())
            self.assertEqual(self.auth.status()["renewal"], "expired")
            self.auth._store("gho_test", 10)
            self.assertEqual(await self.auth.token_for_check(), "gho_test")
            clock.return_value += 11
            self.assertFalse(self.auth.status()["connected"])
            request.assert_not_called()
            self.auth._store("gho_test", 10, "ghr_first", 3600)
            clock.return_value += 11
            self.assertIsNone(await self.auth.token_for_check())
            self.assertEqual(self.auth.status()["renewal"], "expired")
            self.assertIsNone(await self.auth.token_for_check())
            request.assert_called_once()

    async def test_login_retries_with_same_device_code_after_network_recovers(self):
        with mock.patch("github_auth.oauth_post", side_effect=[self.device, TimeoutError(), ConnectionError(),
                                                             self.grant]) as request:
            started = await self.auth.start()
            for delay in (10, 20):
                self.auth.session["next_poll"] = 0
                self.assertEqual(await self.auth.poll(started["id"]),
                                 {"status": "waiting", "retry_in": delay, "retrying": True})
            self.auth.session["next_poll"] = 0
            self.assertEqual(await self.auth.poll(started["id"]), {"status": "connected"})
            self.assertEqual([call.kwargs["device_code"] for call in request.call_args_list[1:]],
                             [self.device["device_code"]] * 3)

    async def test_interrupted_login_stops_after_expiry_or_cancellation(self):
        for cancel in (True, False):
            with self.subTest(cancel=cancel), mock.patch("github_auth.oauth_post", side_effect=[self.device, TimeoutError()]) as request:
                started = await self.auth.start()
                self.auth.session["next_poll"] = 0
                self.assertTrue((await self.auth.poll(started["id"]))["retrying"])
                if cancel:
                    self.auth.cancel(started["id"])
                else:
                    self.auth.session["expires"] = 0
                self.assertEqual(await self.auth.poll(started["id"]), {"status": "expired"})
                self.assertEqual(request.call_count, 2)
                self.assertFalse(self.path.exists())

    async def test_unconfigured_canceled_and_overprivileged_logins_never_store_token(self):
        self.assertEqual(await GitHubAuth(self.path, "").start(), {"status": "unavailable"})
        with mock.patch("github_auth.oauth_post", side_effect=[self.device, self.device, {**self.grant, "scope": "repo"}]) as request:
            first = await self.auth.start()
            self.auth.cancel(first["id"])
            self.assertEqual(await self.auth.poll(first["id"]), {"status": "expired"})
            self.assertEqual(request.call_count, 1)
            restarted = await self.auth.start()
            self.auth.session["next_poll"] = 0
            self.assertEqual(await self.auth.poll(restarted["id"]), {"status": "error"})
        self.assertFalse(self.path.exists())

    async def test_device_flow_disabled_is_reported_from_http_400(self):
        response = mock.MagicMock(status=400)
        response.__enter__.return_value = response
        response.read.return_value = b'{"error":"device_flow_disabled"}'
        with mock.patch("github_auth.https_request", return_value=response):
            self.assertEqual(await self.auth.start(), {"status": "device_flow_disabled"})
            self.assertIsNone(self.auth.session)
            response.read.return_value = b'{"device_code":"invalid-on-error"}'
            self.assertEqual(await self.auth.start(), {"status": "error"})

    def test_oauth_posts_only_to_fixed_github_endpoint_without_redirects(self):
        response = mock.MagicMock(status=200)
        response.__enter__.return_value = response
        response.read.return_value = b'{"error":"authorization_pending"}'
        with mock.patch("github_auth.https_request", return_value=response) as request:
            self.assertEqual(oauth_post("oauth/access_token", device_code="local"), {"error": "authorization_pending"})
        self.assertEqual(request.call_args.args[0], "https://github.com/login/oauth/access_token")
        self.assertEqual(request.call_args.kwargs, {"method": "POST", "body": b"device_code=local"})


class PhoneTests(TestCase):
    def test_english_phone_form_includes_english_validation(self):
        session = PhoneInput("127.0.0.1", "repository", repository_from_url, language="en")
        self.addCleanup(session.close)
        connection = HTTPConnection(session.host, timeout=2)
        self.addCleanup(connection.close)
        path = f"/{session.token}"
        connection.request("GET", path)
        response = connection.getresponse()
        page = response.read().decode()
        self.assertIn('lang="en"', page)
        self.assertIn("Send to Deck", page)
        for url, status, message in (("https://example.com", 400, "Enter a GitHub repository or Releases URL."),
                                     ("https://github.com/owner/repo", 200, "URL sent.")):
            connection.request("POST", path, urlencode({"url": url}), headers={
                "Content-Type": "application/x-www-form-urlencoded", "Origin": f"http://{session.host}",
            })
            response = connection.getresponse()
            self.assertEqual(response.status, status)
            self.assertIn(message, response.read().decode())

    def test_form_keeps_same_origin_for_browser_post(self):
        session = PhoneInput("127.0.0.1", "zip", https_url)
        self.addCleanup(session.close)
        connection = HTTPConnection(session.host, timeout=2)
        self.addCleanup(connection.close)
        path = f"/{session.token}"
        connection.request("GET", path)
        page = connection.getresponse()
        self.assertEqual(page.status, 200)
        self.assertIn(b'<form method="post">', page.read())
        self.assertEqual(page.getheader("Referrer-Policy"), "same-origin")

        url = "https://example.com/plugin.zip"
        connection.request("POST", path, urlencode({"url": url}), headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": f"http://{session.host}",
        })
        result = connection.getresponse()
        self.assertEqual(result.status, 200)
        self.assertIn("地址已发送", result.read().decode("utf-8"))
        self.assertEqual(session.status(), {"status": "received", "url": url})

    def test_phone_posts_one_valid_url_with_no_install_action(self):
        session = PhoneInput("127.0.0.1", "repository", repository_from_url)
        self.addCleanup(session.close)

        def send(value, **headers):
            with_connection = HTTPConnection(session.host, timeout=2)
            try:
                with_connection.request("POST", f"/{session.token}", urlencode({"url": value}), headers={
                    "Content-Type": "application/x-www-form-urlencoded", **headers,
                })
                result = with_connection.getresponse()
                result.read()
                return result.status
            finally:
                with_connection.close()

        self.assertEqual(send("https://github.com/owner/repo", Origin="http://other.example"), 403)
        self.assertEqual(send("https://github.com/owner/repo", Origin="null"), 403)
        self.assertEqual(send("https://other.example"), 400)
        self.assertEqual(session.status(), {"status": "waiting"})
        self.assertEqual(send("https://github.com/owner/repo"), 200)
        self.assertEqual(send("https://github.com/other/repo"), 410)
        self.assertEqual(session.status(), {"status": "received", "url": "https://github.com/owner/repo"})


class PluginTests(IsolatedAsyncioTestCase):
    def make_backend(self, count):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        environment = {"DECKY_PLUGIN_DIR": str(base / "plugins" / "Updater"),
                       "DECKY_PLUGIN_SETTINGS_DIR": str(base / "settings"),
                       "DECKY_PLUGIN_RUNTIME_DIR": str(base / "data"),
                       "UMEYC_GITHUB_CLIENT_ID": "Ov23" + "A" * 16}
        for index in range(count):
            name = f"Plugin-{index:03}"
            folder = base / "plugins" / name
            folder.mkdir(parents=True)
            (folder / "plugin.json").write_text(json.dumps({"name": name}))
            (folder / "package.json").write_text('{"version":"1.0.0"}')
        with mock.patch.dict(os.environ, environment):
            backend = Plugin()
        return backend, environment

    async def test_watch_scan_is_read_only_and_only_selected_eligible_plugins_are_added(self):
        backend, _ = self.make_backend(7)
        for index, version in enumerate(("1.0.0", "1.0.0", "nightly", "1.0.0", "1.0.0", "1.0.0")):
            folder = backend.plugin_dir / f"Plugin-{index:03}"
            (folder / "package.json").write_text(json.dumps({"version": version, "repository": "github:owner/auto"}))
        (backend.plugin_dir / "Plugin-004" / "plugin.json").write_text('{"name":"Plugin-003"}')
        await backend.watch("Plugin-000", "https://github.com/owner/manual")
        backend._save(check_queue=["Plugin-000"], check_manual=True)
        scan = await backend.scan_watch_candidates()
        self.assertEqual([item["name"] for item in scan], ["Plugin-001", "Plugin-005"])
        self.assertEqual(list(backend.settings["watches"]), ["Plugin-000"])

        selected = ["Plugin-000", "Plugin-001", "Plugin-001", "Plugin-002", "Plugin-006"]
        with mock.patch("main.MAX_WATCHES", 1):
            with self.assertRaisesRegex(ValueError, "up to 1"):
                await backend.watch_selected(selected, "en")
        self.assertEqual(list(backend.settings["watches"]), ["Plugin-000"])

        result = await backend.watch_selected(selected)
        expected = {"Plugin-000": "owner/manual", "Plugin-001": "owner/auto"}
        self.assertEqual({watch["name"]: watch["repo"] for watch in result["watches"]}, expected)
        self.assertEqual([item["name"] for item in await backend.scan_watch_candidates()], ["Plugin-005"])
        self.assertEqual(backend.settings["check_queue"], list(expected))
        self.assertEqual(await backend.watch_selected(selected), result)

    async def test_unwatch_unavailable_removes_only_the_still_unavailable_source(self):
        backend, environment = self.make_backend(2)
        for name in ("Plugin-000", "Plugin-001"):
            await backend.watch(name, f"https://github.com/owner/{name}")
        with mock.patch("main.latest_release", side_effect=[{"error": "releaseRepositoryUnavailable"},
                                                            {"error": "releaseNoStable"}]):
            await backend.check()
        with self.assertRaisesRegex(ValueError, "status changed"):
            await backend.unwatch_unavailable("Plugin-001", "owner/plugin-001", "en")
        with self.assertRaisesRegex(ValueError, "status changed"):
            await backend.unwatch_unavailable("Plugin-000", "owner/old-repo", "en")
        backend._save(check_queue=["Plugin-000", "Plugin-001"], check_manual=True)
        self.assertEqual((await backend.unwatch_unavailable("Plugin-000", "owner/plugin-000"))["check_pending"], 1)
        with mock.patch.dict(os.environ, environment):
            backend = Plugin()
        with mock.patch("main.latest_release", return_value={"error": "releaseNoStable"}) as request:
            self.assertEqual((await backend.check())["checked_names"], ["Plugin-001"])
            request.assert_called_once()

    async def test_manual_check_resumes_after_60_across_restarts_with_daily_off(self):
        backend, environment = self.make_backend(65)
        names = [f"Plugin-{index:03}" for index in range(65)]
        for name in names:
            await backend.watch(name, f"https://github.com/owner/{name}")
        release = {"tag": "v1.1.0", "asset": asset("Plugin.zip")}
        with mock.patch("main.time.time", return_value=1000) as clock, \
                mock.patch("main.latest_release", return_value=release) as request:
            first = await backend.check()
            self.assertEqual(first["checked_names"], names[:60])
            self.assertEqual(first["check_pending"], 5)
            self.assertEqual(first["check_retry_at"], 4600)
            self.assertEqual(first["last_checked"], 0)
            self.assertEqual(first["watches"][-1]["status"], "unchecked")
            self.assertEqual(len(await backend.take_notifications()), 60)
            with mock.patch.dict(os.environ, environment):
                backend = Plugin()
            self.assertFalse((await backend.state())["daily"])
            self.assertEqual((await backend.check())["checked_names"], [])
            self.assertEqual((await backend.check_plugin(names[-1]))["checked_names"], [])
            self.assertEqual(await backend._check(True), [])
            self.assertEqual(request.call_count, 60)
            clock.return_value = 4600
            self.assertTrue(backend._scheduled_check_due())
            self.assertEqual(await backend._check(True), names[60:])
            self.assertEqual(request.call_count, 65)
            self.assertEqual(len(await backend.take_notifications()), 5)
            finished = await backend.state()
            self.assertEqual(finished["check_pending"], 0)
            self.assertEqual(finished["last_checked"], 4600)
            self.assertFalse(backend._scheduled_check_due())

    async def test_daily_check_stops_at_header_limit_and_sign_in_resumes_it(self):
        backend, _ = self.make_backend(3)
        names = [f"Plugin-{index:03}" for index in range(3)]
        for name in names:
            await backend.watch(name, f"https://github.com/owner/{name}")
        await backend.set_daily(True)
        backend._save(last_checked=-100_000)

        def fetch(repo, name, token=None, rate_limit=None):
            if token is None:
                rate_limit.update(remaining=0, reset_at=1060)
            return {"tag": "v1.0.0", "asset": asset(f"{name}.zip")}

        with mock.patch("main.time.time", return_value=1000), mock.patch("main.latest_release", side_effect=fetch) as request:
            self.assertEqual(await backend._check(True), names[:1])
            self.assertEqual((await backend.state())["check_retry_at"], 1061)
            self.assertEqual((await backend.state())["last_checked"], -100_000)
            await backend.set_daily(False)
            self.assertFalse((await backend.state())["check_auto_resume"])
            backend.github._store("gho_test", 0)
            self.assertEqual(await backend._check(True), [])
            self.assertEqual(request.call_count, 1)
            await backend.set_daily(True)
            self.assertEqual(await backend._check(True), names[1:])
            self.assertEqual(request.call_count, 3)
            self.assertEqual(request.call_args.kwargs, {"token": "gho_test", "rate_limit": {}})

    async def test_rate_limited_plugin_stays_queued_with_cached_release(self):
        backend, _ = self.make_backend(2)
        first, second = "Plugin-000", "Plugin-001"
        release = {"tag": "v1.1.0", "asset": asset("Plugin.zip")}
        backend._save(watches={first: {"repo": "owner/first", "release": release}, second: {"repo": "owner/second"}})

        def throttle(repo, name, rate_limit):
            rate_limit.update(remaining=15, reset_at=4000, retry_after=90)
            return {"error": "releaseRateLimit"}

        with mock.patch("main.time.time", return_value=1000) as clock, \
                mock.patch("main.latest_release", side_effect=throttle) as request:
            state = await backend.check()
            self.assertEqual(state["checked_names"], [])
            self.assertEqual(state["check_pending"], 2)
            self.assertEqual(state["check_retry_at"], 1090)
            self.assertEqual(state["watches"][0]["release"], release)
            self.assertEqual(await backend._check(True), [])
            request.assert_called_once()
            await backend.unwatch(second)
            clock.return_value = 1090
            request.side_effect = None
            request.return_value = release
            self.assertEqual(await backend._check(True), [first])
            self.assertEqual(request.call_count, 2)

    async def test_release_check_uses_local_login_until_sign_out(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            folder = base / "plugins" / "Test"
            folder.mkdir(parents=True)
            (folder / "plugin.json").write_text('{"name":"Test"}')
            (folder / "package.json").write_text('{"version":"1.0.0"}')
            with mock.patch.dict(os.environ, {"DECKY_PLUGIN_DIR": str(base / "plugins" / "Updater"),
                                             "DECKY_PLUGIN_SETTINGS_DIR": str(base / "settings"),
                                             "DECKY_PLUGIN_RUNTIME_DIR": str(base / "data"),
                                             "UMEYC_GITHUB_CLIENT_ID": "Ov23" + "A" * 16}):
                backend = Plugin()
            await backend.watch("Test", "https://github.com/owner/test")
            backend.github._store("gho_test", 0)
            with mock.patch("main.latest_release", return_value={"tag": "v1.0.0", "asset": asset("Test.zip")}) as request:
                result = await backend.check()
                self.assertEqual(result["github"], {"available": True, "connected": True})
                self.assertNotIn("gho_test", json.dumps(result))
                request.assert_called_once_with("owner/test", "Test", token="gho_test", rate_limit={})
                self.assertEqual(await backend.sign_out_github(), {"status": "signed_out"})
                result = await backend.check_plugin("Test")
                self.assertFalse(result["github"]["connected"])
                self.assertEqual(request.call_args, mock.call("owner/test", "Test", rate_limit={}))

    async def test_saved_login_survives_failed_checks_and_backend_restart(self):
        backend, environment = self.make_backend(1)
        await backend.watch("Plugin-000", "https://github.com/owner/test")
        backend.github._store("gho_test", 0)
        release = {"tag": "v1.1.0", "asset": asset("Test.zip")}
        with mock.patch.dict(os.environ, environment), mock.patch(
            "main.latest_release", side_effect=[TimeoutError(), ConnectionError(), {"error": "releaseAuthExpired"}, release]
        ) as request:
            for expected in ("error", "error", "error", "update"):
                backend = Plugin()
                self.assertTrue((await backend.state())["github"]["connected"])
                result = await backend.check()
                self.assertEqual(result["watches"][0]["status"], expected)
                self.assertTrue(result["github"]["connected"])
                self.assertEqual(request.call_args.kwargs["token"], "gho_test")

    async def test_renewal_outage_preserves_login_and_resumes_despite_anonymous_limit(self):
        backend, environment = self.make_backend(1)
        name = "Plugin-000"
        await backend.watch(name, "https://github.com/owner/test")
        grant = {"access_token": "gho_renewed", "token_type": "bearer", "scope": "", "expires_in": 28800,
                 "refresh_token": "ghr_next", "refresh_token_expires_in": 15897600}
        release = {"tag": "v1.1.0", "asset": asset("Test.zip")}
        with mock.patch.dict(os.environ, environment), mock.patch("main.time.time", return_value=100000) as clock, \
                mock.patch("github_auth.oauth_post", side_effect=[TimeoutError(), grant]) as renew, \
                mock.patch("main.latest_release", return_value=release) as fetch:
            backend.github._store("gho_test", 28800, "ghr_first", 15897600)
            backend._save(daily=True, anonymous_quota={"remaining": 0, "reset_at": 200000})
            clock.return_value += 9 * 3600
            backend = Plugin()
            self.assertTrue(backend._scheduled_check_due())
            failed = await backend.check_plugin(name)
            self.assertEqual(failed["github"]["renewal"], "retry")
            self.assertEqual(failed["check_retry_at"], 0)
            self.assertEqual(failed["checked_names"], [])
            fetch.assert_not_called()
            self.assertEqual(await backend._check(True), [name])
            self.assertEqual(fetch.call_args.kwargs["token"], "gho_renewed")
            self.assertEqual((await backend.check())["checked_names"], [name])
            self.assertEqual(renew.call_count, 2)
            self.assertNotIn("ghr_", json.dumps(await backend.state()))

    async def test_signed_in_rate_limit_pauses_manual_single_and_scheduled_checks(self):
        backend, _ = self.make_backend(2)
        names = ["Plugin-000", "Plugin-001"]
        for name in names:
            await backend.watch(name, f"https://github.com/owner/{name}")
        backend.github._store("gho_test", 0)

        def limited(_repo, _name, token, rate_limit):
            self.assertEqual(token, "gho_test")
            rate_limit.update(remaining=0, reset_at=1060)
            return {"error": "releaseRateLimit"}

        with mock.patch("main.time.time", return_value=1000) as clock, \
                mock.patch("main.latest_release", side_effect=limited) as request:
            paused = await backend.check()
            self.assertEqual(paused["check_retry_at"], 1061)
            self.assertEqual(paused["check_pending"], 2)
            self.assertEqual((await backend.check_plugin(names[0]))["checked_names"], [])
            self.assertEqual((await backend.check())["checked_names"], [])
            self.assertEqual(await backend._check(True), [])
            request.assert_called_once()

            clock.return_value = 1061
            request.side_effect = None
            request.return_value = {"tag": "v1.0.0", "asset": asset("Test.zip")}
            self.assertEqual((await backend.state())["check_retry_at"], 0)
            self.assertEqual(await backend._check(True), names)
            self.assertEqual((await backend.state())["check_pending"], 0)

    async def test_prepare_returns_localized_timeout_and_allows_retry(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            plugins = base / "plugins"
            plugins.mkdir()
            with mock.patch.dict(os.environ, {"DECKY_PLUGIN_DIR": str(plugins / "Updater"),
                                             "DECKY_PLUGIN_SETTINGS_DIR": str(base / "settings"),
                                             "DECKY_PLUGIN_RUNTIME_DIR": str(base / "data")}):
                backend = Plugin()
            url = "https://example.com/Test.zip"
            backend.settings["watches"]["Test Plugin"] = {
                "release": {"tag": "v1.10.0", "asset": {"url": url}},
            }
            with mock.patch("downloads.open_https", side_effect=TimeoutError):
                self.assertEqual(await backend.prepare_update("Test Plugin", "v1.10.0", url),
                                 {"error": "ZIP 下载超时，请检查 Deck 的网络后重试"})
                self.assertEqual(await backend.prepare_install(url, language="en"),
                                 {"error": "ZIP download timed out. Check the Deck’s network and try again."})
            self.assertEqual(list(backend.staging.iterdir()), [])

            def write_zip(_url, path, _digest):
                package_zip(path)
                return sha256(path.read_bytes()).hexdigest()

            with mock.patch("main.download_zip", side_effect=write_zip):
                result = await backend.prepare_install(url)
            candidate = result["candidate"]
            self.assertEqual((candidate["name"], candidate["version"], candidate["kind"]),
                             ("Test Plugin", "1.10.0", 0))
            archive, = backend.staging.iterdir()
            self.assertEqual(candidate["artifact"], archive.as_uri())
            self.assertEqual(candidate["sha256"], sha256(archive.read_bytes()).hexdigest())

    async def test_notification_rearms_only_after_install_and_supports_daily_checks(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            plugin = base / "plugins" / "Test"
            plugin.mkdir(parents=True)
            (plugin / "plugin.json").write_text('{"name":"Test"}')
            package = plugin / "package.json"
            package.write_text('{"version":"1.0.0"}')
            with mock.patch.dict(os.environ, {"DECKY_PLUGIN_DIR": str(base / "plugins" / "Updater"),
                                             "DECKY_PLUGIN_SETTINGS_DIR": str(base / "settings"),
                                             "DECKY_PLUGIN_RUNTIME_DIR": str(base / "data")}):
                backend = Plugin()
                await backend.watch("Test", "https://github.com/owner/test")
                release = {"tag": "v1.1.0", "asset": asset("Test.zip")}
                with mock.patch("main.latest_release", return_value=release) as request:
                    await backend.check()
                    backend = Plugin()
                    self.assertEqual(await gather(backend.take_notifications(), backend.take_notifications()),
                                     [[{"name": "Test", "tag": "v1.1.0"}], []])
                    backend = Plugin()
                    await backend.check()
                    self.assertEqual(await backend.take_notifications(), [])
                    request.return_value = {"error": "releaseNetworkError"}
                    await backend.check()
                    self.assertEqual(await backend.take_notifications(), [])
                    request.return_value = {**release, "tag": "v1.2.0"}
                    await backend.check_plugin("Test")
                    self.assertEqual(await backend.take_notifications(), [])

                    package.write_text('{"version":"1.1.0"}')
                    backend._save(daily=True, last_checked=0)
                    await backend._check(True)
                    self.assertEqual(await backend.take_notifications(), [{"name": "Test", "tag": "v1.2.0"}])
                    self.assertEqual(await backend.take_notifications(), [])
                    package.write_text('{"version":"1.2.0"}')
                    await backend.check()
                    self.assertEqual(await backend.take_notifications(), [])

    async def test_check_one_plugin_keeps_other_watches_and_full_check_timestamp(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            for name in ("Selected", "Other"):
                folder = base / "plugins" / name
                folder.mkdir(parents=True)
                (folder / "plugin.json").write_text(json.dumps({"name": name}))
                (folder / "package.json").write_text('{"version":"1.9.0"}')
            with mock.patch.dict(os.environ, {"DECKY_PLUGIN_DIR": str(base / "plugins" / "Updater"),
                                             "DECKY_PLUGIN_SETTINGS_DIR": str(base / "settings"),
                                             "DECKY_PLUGIN_RUNTIME_DIR": str(base / "data")}):
                backend = Plugin()
                await backend.watch("Selected", "https://github.com/owner/selected")
                await backend.watch("Other", "https://github.com/owner/other")
                backend._save(last_checked=123)
                release = {"tag": "v1.10.0", "asset": asset("Selected.zip")}
                with mock.patch("main.latest_release", return_value=release) as request:
                    await backend.check_plugin("Selected")
                    with self.assertRaisesRegex(ValueError, "不在监听列表"):
                        await backend.check_plugin("Absent")
                    with self.assertRaisesRegex(ValueError, "no longer watched"):
                        await backend.check_plugin("Absent", "en")
                    request.assert_called_once_with("owner/selected", "Selected", rate_limit={})

                result = await Plugin().state()
                self.assertEqual(result["last_checked"], 123)
                self.assertEqual({watch["name"]: watch["status"] for watch in result["watches"]},
                                 {"Selected": "update", "Other": "unchecked"})

    async def test_manual_check_returns_update_and_specific_errors_together(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            with mock.patch.dict(os.environ, {"DECKY_PLUGIN_DIR": str(base / "plugins" / "Updater"),
                                             "DECKY_PLUGIN_SETTINGS_DIR": str(base / "settings"),
                                             "DECKY_PLUGIN_RUNTIME_DIR": str(base / "data")}):
                backend = Plugin()
            for name in ("Update", "Timeout", "TLS"):
                folder = base / "plugins" / name
                folder.mkdir(parents=True)
                (folder / "plugin.json").write_text(json.dumps({"name": name}))
                (folder / "package.json").write_text('{"version":"1.0.0"}')
                await backend.watch(name, f"https://github.com/owner/{name}")

            release = {"tag": "v1.1.0", "asset": asset("Update.zip")}
            with mock.patch("main.latest_release", side_effect=[release, socket.timeout(), ssl.SSLEOFError()]):
                result = await backend.check()
            watches = {watch["name"]: watch for watch in result["watches"]}
            self.assertEqual(watches["Update"]["status"], "update")
            self.assertEqual(watches["Timeout"]["release"], {"error": "releaseTimeout"})
            self.assertEqual(watches["TLS"]["release"], {"error": "releaseTlsError"})
            self.assertEqual(await backend.take_notifications(), [{"name": "Update", "tag": "v1.1.0"}])

    async def test_watch_check_persist_and_reread_local_version(self):
        with TemporaryDirectory() as directory:
            base = Path(directory)
            existing = base / "plugins" / "Test"
            existing.mkdir(parents=True)
            (existing / "plugin.json").write_text('{"name":"Test Plugin"}')
            package = existing / "package.json"
            package.write_text('{"version":"1.9.0"}')
            with mock.patch.dict(os.environ, {"DECKY_PLUGIN_DIR": str(base / "plugins" / "Updater"),
                                             "DECKY_PLUGIN_SETTINGS_DIR": str(base / "settings"),
                                             "DECKY_PLUGIN_RUNTIME_DIR": str(base / "data")}):
                backend = Plugin()
                result = await backend.watch("Test Plugin", "https://github.com/owner/repo")
                self.assertEqual(result["watches"][0]["status"], "unchecked")
                with mock.patch("releases.open_https", fake_release([asset("Test Plugin.zip")])):
                    result = await backend.check()
                self.assertEqual(result["watches"][0]["status"], "update")
                self.assertGreater(result["last_checked"], 0)
                self.assertTrue((await backend.set_daily(True))["daily"])
                backend = Plugin()
                package.write_text('{"version":"1.10.0"}')
                local = await backend.state()
                self.assertTrue(local["daily"])
                self.assertEqual(local["watches"][0]["status"], "current")
                with mock.patch("main.latest_release") as request:
                    await backend._check(True)
                    request.assert_not_called()
                self.assertEqual((await backend.unwatch("Test Plugin"))["watches"], [])
