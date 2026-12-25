"""The liveware CLI follows the CDN's latest release, verified against its SHA256SUMS."""
import hashlib
import io
import json
import os
import threading
import urllib.error
from pathlib import Path

import pytest

from clawchat_gateway import liveware_cli as cli

ASSET = 'liveware-linux-amd64'
BODY = b'obvious-placeholder-liveware-binary'
BODY_NEW = b'obvious-placeholder-liveware-binary-newer'
V1, V2 = 'v0.0.57', 'v0.0.58'


def sha(body):
    return hashlib.sha256(body).hexdigest()


class Response(io.BytesIO):
    status = 200


class CDN:
    """In-memory release CDN; every request of the module goes through ``_open``."""

    def __init__(self, monkeypatch):
        self.files = {}
        self.calls = []
        monkeypatch.setattr(cli, '_open', self.open)

    def publish(self, version, body, *, latest=True, sums=None):
        self.files[f'releases/{version}/{ASSET}'] = body
        self.files[f'releases/{version}/SHA256SUMS'] = (
            sums if sums is not None else f'{sha(body)}  {ASSET}\n').encode()
        if latest:
            self.files['version.txt'] = f'{version}\n'.encode()

    def open(self, url, timeout):
        self.calls.append((url, timeout))
        assert url.startswith(cli.LIVEWARE_BASE_URL)
        value = self.files.get(url[len(cli.LIVEWARE_BASE_URL):])
        if callable(value):
            value = value()
        if isinstance(value, BaseException):
            raise value
        if value is None:
            raise urllib.error.HTTPError(url, 404, 'not found', None, None)
        return value if isinstance(value, Response) else Response(value)

    def paths(self):
        return [url[len(cli.LIVEWARE_BASE_URL):] for url, _ in self.calls]


@pytest.fixture
def root(monkeypatch):
    monkeypatch.setattr(cli.shutil, 'which', lambda _: None)
    monkeypatch.setattr(cli, 'platform_assets', lambda: ASSET)
    monkeypatch.setattr(cli, 'liveware_binary_name', lambda: 'liveware')
    monkeypatch.setattr(cli, '_verified', None)
    monkeypatch.delenv(cli.LIVEWARE_CLI_VERSION_ENV, raising=False)
    cli.liveware_dir().mkdir(parents=True)
    return cli.liveware_dir()


@pytest.fixture
def cdn(monkeypatch):
    return CDN(monkeypatch)


def current(root):
    return json.loads((root / 'current.json').read_text())


def test_parsers_and_platform_assets():
    assert cli.parse_version('v0.0.57\n') == 'v0.0.57'
    assert cli.parse_version('v10.2.33  ') == 'v10.2.33'
    for bad in ('0.0.57', 'v0.0', ' v0.0.57', 'v0.0.57-rc1', 'v0.0.٥', 'latest', ''):
        assert cli.parse_version(bad) is None
    assert cli._version_key('v0.10.0') > cli._version_key('v0.9.9')
    digest = sha(BODY)
    text = f'{"a" * 64}  liveware-darwin-arm64\n{digest.upper()} *{ASSET}\nnot a line\n'
    assert cli.parse_sha256sums(text, ASSET) == digest
    assert cli.parse_sha256sums(text, 'liveware-windows-arm64.exe') is None
    conflict = f'{digest}  {ASSET}\n{"b" * 64}  {ASSET}\n'
    assert cli.parse_sha256sums(conflict, ASSET) is None
    assert cli.platform_assets('windows', 'arm64') == 'liveware-windows-arm64.exe'
    assert cli.platform_assets('windows', 'amd64') == 'liveware-windows-amd64.exe'
    assert cli.platform_assets('unsupported', 'arm64') is None


def test_latest_release_is_verified_cached_and_current(root, cdn, caplog):
    cdn.publish(V1, BODY)
    seen_modes = []

    class Checked(Response):
        def read(self, size=-1):
            temps = [p for p in (root / V1).iterdir() if p.name != 'liveware']
            seen_modes.extend(p.stat().st_mode & 0o777 for p in temps)
            return super().read(size)
    cdn.files[f'releases/{V1}/{ASSET}'] = lambda: Checked(BODY)
    caplog.set_level('INFO')
    cli.ensure_liveware_cli()
    binary = root / V1 / 'liveware'
    assert binary.read_bytes() == BODY
    record = current(root)
    assert record['version'] == V1 and record['sha256'] == sha(BODY)
    assert record['checkedAt'].endswith('Z')
    if os.name != 'nt':
        assert seen_modes and set(seen_modes) == {0o600}
        assert binary.stat().st_mode & 0o777 == 0o755
        assert (root / 'current.json').stat().st_mode & 0o777 == 0o600
    assert cli.resolve_liveware_path() == str(binary)
    assert (root / 'liveware').read_bytes() == BODY  # flat copy for older skills
    if os.name != 'nt':
        assert (root / 'liveware').stat().st_mode & 0o777 == 0o755
    assert cdn.paths() == ['version.txt', f'releases/{V1}/SHA256SUMS', f'releases/{V1}/{ASSET}']
    assert [t for _, t in cdn.calls] == [10.0, 10.0, 60]
    assert V1 in caplog.text and sha(BODY) in caplog.text
    # Unchanged latest: one version.txt request, nothing else, checkedAt refreshed.
    cdn.calls.clear()
    cli.ensure_liveware_cli()
    assert cdn.paths() == ['version.txt']
    assert current(root)['version'] == V1


def test_digest_mismatch_keeps_current_and_never_publishes(root, cdn, monkeypatch, caplog):
    monkeypatch.setattr(cli, '_DOWNLOAD_RETRY_DELAY', 0.0)
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    cdn.publish(V2, BODY_NEW, sums=f'{sha(b"something else")}  {ASSET}\n')
    cdn.calls.clear()
    cli.ensure_liveware_cli()
    assert cdn.paths().count(f'releases/{V2}/{ASSET}') == 2  # one retry
    assert 'digest mismatch' in caplog.text and 'download skipped' in caplog.text
    assert current(root)['version'] == V1
    assert not (root / V2 / 'liveware').exists()
    assert list((root / V2).iterdir()) == []
    assert cli.resolve_liveware_path() == str(root / V1 / 'liveware')


@pytest.mark.parametrize('sums', ['', f'{"c" * 64}  liveware-darwin-arm64\n',
                                  f'{"c" * 64}  {ASSET}\n{"d" * 64}  {ASSET}\n'])
def test_missing_or_conflicting_platform_entry_means_unavailable(root, cdn, caplog, sums):
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    cdn.publish(V2, BODY_NEW, sums=sums)
    cdn.calls.clear()
    cli.ensure_liveware_cli()
    assert f'releases/{V2}/{ASSET}' not in cdn.paths()
    assert 'no usable SHA256SUMS entry' in caplog.text
    assert current(root)['version'] == V1
    assert cli.resolve_liveware_path() == str(root / V1 / 'liveware')


def test_never_downgrades_on_rolled_back_pointer(root, cdn, caplog):
    cdn.publish(V1, BODY, latest=False)
    cdn.publish(V2, BODY_NEW)
    cli.ensure_liveware_cli()
    cdn.files['version.txt'] = f'{V1}\n'.encode()
    cdn.calls.clear()
    cli.ensure_liveware_cli()
    assert cdn.paths() == ['version.txt']
    assert 'not downgrading' in caplog.text
    assert current(root)['version'] == V2
    assert cli.resolve_liveware_path() == str(root / V2 / 'liveware')


@pytest.mark.parametrize('failure', ['network', 'timeout', 'status', 'throttled', 'malformed',
                                     'too-large', 'not-found'])
def test_cdn_failure_keeps_cached_current(root, cdn, monkeypatch, caplog, failure):
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    before = current(root)
    cdn.files['version.txt'] = {
        'network': OSError('placeholder network error'),
        'timeout': TimeoutError('placeholder timeout'),
        'status': urllib.error.HTTPError('u', 503, 'busy', None, None),
        'throttled': urllib.error.HTTPError('u', 429, 'slow down', None, None),
        'malformed': b'latest\n',
        'too-large': b'v' * 2048,
        'not-found': None,
    }[failure]
    sleeps = []
    original = cli._fetch_small
    monkeypatch.setattr(cli, '_fetch_small',
                        lambda url, limit: original(url, limit, sleep=sleeps.append))
    cdn.calls.clear()
    cli.ensure_liveware_cli()
    retried = failure in ('network', 'timeout', 'status', 'throttled')
    assert cdn.paths() == ['version.txt'] * (2 if retried else 1)
    assert sleeps == ([2.0] if retried else [])
    assert current(root)['version'] == before['version']
    assert current(root)['sha256'] == before['sha256']
    assert cli.resolve_liveware_path() == str(root / V1 / 'liveware')
    assert 'WARNING' in caplog.text


@pytest.mark.parametrize('cdn_up', [True, False])
def test_orphan_temps_are_swept_even_without_cdn(root, cdn, cdn_up):
    """A process that exits mid-download leaves its temp file; the next check removes it."""
    if cdn_up:
        cdn.publish(V1, BODY)
    version_dir = root / 'v0.0.56'
    version_dir.mkdir()
    orphans = [root / 'tmpab12_xyz', version_dir / 'tmp0123abcd',
               root / '.liveware.ab12_xyz.tmp', root / '.current.json.ab12_xyz.tmp']
    kept = [root / 'tmp-notes.txt', root / 'tmpab12_xyz.bak', root / 'other' / 'tmpab12_xyz']
    kept[-1].parent.mkdir()
    for path in orphans + kept:
        path.write_bytes(b'partial')
    (root / 'tmpdirectory').mkdir()
    (root / 'tmpdirec_ry').mkdir()  # matches the name but is not a file
    cli.ensure_liveware_cli()
    assert not [path for path in orphans if path.exists()]
    assert all(path.exists() for path in kept) and (root / 'tmpdirec_ry').is_dir()
    assert (cli.resolve_liveware_path() is not None) is cdn_up


def test_temps_are_not_swept_without_the_install_lock(root, cdn, monkeypatch):
    live = root / 'tmpab12_xyz'
    live.write_bytes(b'another process is downloading')
    def busy(fd, *, release=False):
        raise TimeoutError('placeholder lock timeout')
    monkeypatch.setattr(cli, '_lock_install_file', busy)
    cli.ensure_liveware_cli()
    assert live.exists() and cdn.calls == []


def test_undeletable_orphan_does_not_block_install(root, cdn, monkeypatch):
    cdn.publish(V1, BODY)
    orphan = root / 'tmpab12_xyz'
    orphan.write_bytes(b'partial')
    real_unlink = os.unlink
    def unlink(path, *args, **kwargs):
        if os.fspath(path) == str(orphan):
            raise PermissionError('placeholder in use')
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(cli.os, 'unlink', unlink)
    cli.ensure_liveware_cli()
    assert orphan.exists()
    assert cli.resolve_liveware_path() == str(root / V1 / 'liveware')


def test_legacy_flat_path_tracks_current(root, cdn, monkeypatch, caplog):
    """Older bundled skills run <dir>/liveware directly; it follows every switch."""
    (root / 'liveware').write_bytes(b'obvious-placeholder-old-pinned-cli')
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    flat = root / 'liveware'
    assert flat.read_bytes() == BODY
    held = flat.open('rb')  # a command still running the flat copy (POSIX: same inode)
    try:
        cdn.publish(V2, BODY_NEW)
        real_write = cli.atomic_file.atomic_write_bytes
        def busy_flat(path, *args, **kwargs):
            if Path(path) == flat:
                raise PermissionError('placeholder in use')
            return real_write(path, *args, **kwargs)
        monkeypatch.setattr(cli.atomic_file, 'atomic_write_bytes', busy_flat)
        cli.ensure_liveware_cli()
        # The switch itself succeeds; the busy flat copy is kept for now.
        assert current(root)['version'] == V2
        assert cli.resolve_liveware_path() == str(root / V2 / 'liveware')
        assert flat.read_bytes() == BODY
        assert 'legacy path not updated' in caplog.text
        monkeypatch.setattr(cli.atomic_file, 'atomic_write_bytes', real_write)
        cdn.calls.clear()
        cli.ensure_liveware_cli()  # next check: version unchanged, flat copy caught up
        assert cdn.paths() == ['version.txt']
        assert flat.read_bytes() == BODY_NEW
        if os.name != 'nt':
            assert held.read() == BODY  # the running copy was never rewritten in place
    finally:
        held.close()
    # The flat copy is never what the plugin itself resolves.
    flat.write_bytes(b'tampered-placeholder-binary')
    assert cli.resolve_liveware_path() == str(root / V2 / 'liveware')


def test_never_installed_and_cdn_down_means_unavailable(root, cdn, monkeypatch, caplog):
    monkeypatch.setattr(cli, '_DOWNLOAD_RETRY_DELAY', 0.0)
    cdn.files['version.txt'] = OSError('placeholder network error')
    # A binary left by an older plugin release is neither trusted nor deleted.
    (root / 'liveware').write_bytes(BODY)
    (root / 'liveware').chmod(0o755)
    cli.ensure_liveware_cli()
    assert cli.resolve_liveware_path() is None
    assert not (root / 'current.json').exists()
    assert (root / 'liveware').read_bytes() == BODY
    assert 'download skipped' in caplog.text


@pytest.mark.parametrize('content', ['not json', '[]', '{"version": "v0.0.57"}',
                                     '{"version": "../x", "sha256": "%s", "checkedAt": "t"}' % ('0' * 64),
                                     '{"version": "v0.0.57", "sha256": "XYZ", "checkedAt": "t"}'])
def test_malformed_current_json_means_not_installed(root, content):
    (root / V1).mkdir()
    (root / V1 / 'liveware').write_bytes(BODY)
    (root / V1 / 'liveware').chmod(0o755)
    (root / 'current.json').write_text(content)
    assert cli.read_current(root) is None
    assert cli.resolve_liveware_path() is None


def test_env_pin_overrides_latest_and_may_downgrade(root, cdn, monkeypatch, caplog):
    cdn.publish(V1, BODY, latest=False)
    cdn.publish(V2, BODY_NEW)
    cli.ensure_liveware_cli()
    assert current(root)['version'] == V2
    monkeypatch.setenv(cli.LIVEWARE_CLI_VERSION_ENV, V1)
    cdn.calls.clear()
    cli.ensure_liveware_cli()
    assert 'version.txt' not in cdn.paths()
    assert current(root)['version'] == V1
    assert cli.resolve_liveware_path() == str(root / V1 / 'liveware')
    assert (root / V2 / 'liveware').exists()  # previous version kept
    monkeypatch.setenv(cli.LIVEWARE_CLI_VERSION_ENV, '0.0.58 placeholder-invalid')
    cdn.calls.clear()
    cli.ensure_liveware_cli()
    assert not cdn.calls
    assert 'ignoring invalid' in caplog.text and 'placeholder-invalid' not in caplog.text
    assert current(root)['version'] == V1
    monkeypatch.delenv(cli.LIVEWARE_CLI_VERSION_ENV)
    cli.ensure_liveware_cli()
    assert current(root)['version'] == V2


def test_switch_keeps_running_binary_and_prunes_older_versions(root, cdn):
    V3 = 'v0.1.0'
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    running = cli.resolve_liveware_path()  # a long-running command started on V1
    cdn.publish(V2, BODY_NEW)
    cli.ensure_liveware_cli()
    assert Path(running).read_bytes() == BODY  # never replaced in place
    assert cli.resolve_liveware_path() == str(root / V2 / 'liveware')
    (root / 'unrelated').mkdir()
    cdn.publish(V3, b'obvious-placeholder-liveware-binary-v3')
    cli.ensure_liveware_cli()
    names = sorted(p.name for p in root.iterdir())
    assert names == sorted(['.install.lock', 'current.json', 'liveware', 'unrelated', V2, V3])


def test_recheck_loop_runs_every_24_hours_until_stopped(monkeypatch):
    waits, checks = [], []
    stop = threading.Event()

    def wait(timeout):
        waits.append(timeout)
        if len(waits) == 3:
            return True
        return False
    stop.wait = wait
    monkeypatch.setattr(cli, '_stop_event', stop)
    monkeypatch.setattr(cli, '_done_event', threading.Event())
    monkeypatch.setattr(cli, 'ensure_liveware_cli', lambda: checks.append(cli._done_event.is_set()))
    cli._ensure_and_signal()
    assert checks == [False, True, True]  # startup check signals readiness first
    assert waits == [24 * 60 * 60.0] * 3


async def test_background_api_starts_once_and_signals_completion(monkeypatch):
    monkeypatch.setattr(cli, '_started', False)
    monkeypatch.setattr(cli, '_done_event', threading.Event())
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(cli, '_stop_event', stop)
    installs, threads = [], []
    monkeypatch.setattr(cli, 'ensure_liveware_cli', lambda: installs.append(True))

    class Thread:
        def __init__(self, **kwargs):
            threads.append(kwargs)

        def start(self):
            threads[-1]['target']()
    monkeypatch.setattr(cli.threading, 'Thread', Thread)
    await cli.wait_liveware_cli_ready()
    cli.ensure_liveware_cli_background()
    cli.ensure_liveware_cli_background()
    await cli.wait_liveware_cli_ready()
    assert installs == [True] and len(threads) == 1
    assert threads[0]['daemon'] is True and cli._done_event.is_set()


@pytest.mark.parametrize('url,allowed', [
    ('https://media.clawling.chat/liveware/version.txt', True),
    ('https://media.clawling.chat:443/liveware/x', True),
    ('http://media.clawling.chat/liveware/version.txt', False),
    ('https://example.invalid/liveware/version.txt', False),
    ('https://media.clawling.chat.example.invalid/x', False),
    ('https://placeholder' + chr(64) + 'media.clawling.chat/x', False),  # userinfo
    ('https://media.clawling.chat:8443/x', False),
])
def test_only_https_on_the_fixed_host(url, allowed):
    assert cli._allowed_url(url) is allowed


def test_cross_host_redirect_refused_same_host_followed():
    import urllib.request
    handler = cli._SameHostRedirect()
    assert handler.max_redirections == 3
    request = urllib.request.Request('https://media.clawling.chat/liveware/version.txt')
    closed = []

    class Body(io.BytesIO):
        def close(self):
            closed.append(True)
            super().close()
    with pytest.raises(cli.LivewareRedirectRefused):
        handler.redirect_request(request, Body(b''), 302, 'Found', {},
                                 'https://example.invalid/liveware/version.txt')
    assert closed
    with pytest.raises(cli.LivewareRedirectRefused):
        handler.redirect_request(request, Body(b''), 301, 'Moved', {},
                                 'http://media.clawling.chat/liveware/version.txt')
    followed = handler.redirect_request(request, Body(b''), 302, 'Found', {},
                                        'https://media.clawling.chat/liveware/releases/v0.0.57/x')
    assert followed.full_url.endswith('/releases/v0.0.57/x')
    # Every hop counts, even a same-origin loop between two URLs.
    hop = request
    for n in range(3):
        hop = handler.redirect_request(hop, Body(b''), 302, 'Found', {},
                                       f'https://media.clawling.chat/liveware/{"ab"[n % 2]}')
    with pytest.raises(cli.LivewareRedirectRefused, match='limit'):
        handler.redirect_request(hop, Body(b''), 302, 'Found', {},
                                 'https://media.clawling.chat/liveware/b')


def test_open_rejects_foreign_url_and_final_redirect_target(monkeypatch):
    monkeypatch.setattr(cli._opener, 'open', lambda *_a, **_k: pytest.fail('network forbidden'))
    with pytest.raises(cli.LivewareRedirectRefused):
        cli._open('https://example.invalid/liveware/version.txt', 10)

    class Final(Response):
        def geturl(self):
            return 'https://example.invalid/elsewhere'
    final = Final(b'v0.0.57')
    seen = []

    def fake_open(request, timeout):
        seen.append((request.get_header('User-agent'), timeout))
        return final
    monkeypatch.setattr(cli._opener, 'open', fake_open)
    with pytest.raises(cli.LivewareRedirectRefused):
        cli._open(cli.LIVEWARE_BASE_URL + 'version.txt', 10)
    assert final.closed
    assert seen == [('clawchat-liveware-installer', 10)]


def test_redirect_refusal_is_not_retried(root, cdn, caplog):
    cdn.files['version.txt'] = cli.LivewareRedirectRefused('refused')
    cli.ensure_liveware_cli()
    assert cdn.paths() == ['version.txt']
    assert 'LivewareRedirectRefused' in caplog.text and cli.resolve_liveware_path() is None


@pytest.mark.parametrize('damage', ['missing', 'binary', 'not-executable'])
def test_invalid_current_binary_is_replaced(root, cdn, damage):
    if damage == 'not-executable' and os.name == 'nt':
        pytest.skip('POSIX executable mode required')
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    binary = root / V1 / 'liveware'
    if damage == 'missing':
        binary.unlink()
    elif damage == 'not-executable':
        binary.chmod(0o600)
    else:
        binary.write_bytes(b'tampered-placeholder-binary')
    assert cli.resolve_liveware_path() is None
    cli.ensure_liveware_cli()
    assert binary.read_bytes() == BODY and cli.resolve_liveware_path() == str(binary)


@pytest.mark.parametrize('failure', ['network', 'timeout', 'status', 'empty', 'digest'])
def test_binary_retry_once_then_install(root, cdn, caplog, failure):
    bad = {'network': OSError('placeholder network error'), 'timeout': TimeoutError(),
           'status': Response(BODY), 'empty': Response(b''), 'digest': Response(b'wrong')}[failure]
    if failure == 'status':
        bad.status = 503
    steps = [bad, Response(BODY)]
    cdn.files['releases/v/x'] = lambda: steps.pop(0)
    dest = root / 'liveware'
    sleeps = []
    cli._download(cli.LIVEWARE_BASE_URL + 'releases/v/x', dest, sha(BODY), sleep=sleeps.append)
    assert len(cdn.calls) == 2 and sleeps == [2.0]
    assert dest.read_bytes() == BODY
    assert list(root.iterdir()) == [dest]
    if failure == 'digest':
        assert 'expected=' in caplog.text and 'actual=' in caplog.text


def test_binary_redirect_refusal_is_not_retried(root, cdn):
    steps = [cli.LivewareRedirectRefused('refused'), Response(BODY)]
    cdn.files['releases/v/x'] = lambda: steps.pop(0)
    sleeps = []
    with pytest.raises(cli.LivewareRedirectRefused):
        cli._download(cli.LIVEWARE_BASE_URL + 'releases/v/x', root / 'liveware', sha(BODY),
                      sleep=sleeps.append)
    assert len(cdn.calls) == 1 and not sleeps
    assert not list(root.iterdir())


def test_metadata_deadline_bounds_a_trickling_response(root, cdn, monkeypatch, caplog):
    import time
    release = threading.Event()

    class Trickle(Response):
        def read(self, size=-1):
            release.wait(5)  # a read that never returns within the deadline
            return super().read(size)
    cdn.files['version.txt'] = lambda: Trickle(b'v0.0.57\n')
    monkeypatch.setattr(cli, '_META_TIMEOUT', 0.1)
    monkeypatch.setattr(cli, '_DOWNLOAD_RETRY_DELAY', 0.0)
    started = time.monotonic()
    try:
        cli.ensure_liveware_cli()
        elapsed = time.monotonic() - started
    finally:
        release.set()
    assert elapsed < 2
    assert cdn.paths() == ['version.txt', 'version.txt']  # timeout is retried once
    assert 'metadata deadline exceeded' in caplog.text
    assert not (root / 'current.json').exists()


def test_bad_download_never_overwrites(root, cdn):
    dest = root / 'liveware'
    dest.write_bytes(b'previous-placeholder')
    cdn.files['releases/v/x'] = b'wrong'
    with pytest.raises(RuntimeError, match='digest mismatch'):
        cli._download(cli.LIVEWARE_BASE_URL + 'releases/v/x', dest, sha(BODY), sleep=lambda _: None)
    assert dest.read_bytes() == b'previous-placeholder'
    assert list(root.iterdir()) == [dest]


def test_size_cap_cleans_temp(root, cdn, monkeypatch):
    monkeypatch.setattr(cli, '_DOWNLOAD_MAX_BYTES', 2)
    cdn.files['releases/v/x'] = BODY
    with pytest.raises(RuntimeError, match='size cap'):
        cli._download(cli.LIVEWARE_BASE_URL + 'releases/v/x', root / 'liveware', sha(BODY),
                      sleep=lambda _: None)
    assert not list(root.iterdir())


def test_total_deadline_fences_late_worker(root, cdn, monkeypatch):
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    class Blocked(Response):
        def read(self, size=-1):
            entered.set()
            release.wait(2)
            return super().read(size)

        def __exit__(self, *args):
            try:
                return super().__exit__(*args)
            finally:
                exited.set()
    cdn.files['releases/v/x'] = Blocked(BODY)
    monkeypatch.setattr(cli, '_DOWNLOAD_DEADLINE', 0.1)
    try:
        with pytest.raises(TimeoutError, match='deadline'):
            cli._download(cli.LIVEWARE_BASE_URL + 'releases/v/x', root / 'liveware', sha(BODY))
        assert entered.is_set() and not list(root.iterdir())
    finally:
        release.set()
        assert exited.wait(2)
    for thread in threading.enumerate():
        if thread.name == 'clawchat-liveware-download':
            thread.join(2)
    assert not list(root.iterdir())


@pytest.mark.skipif(os.name == 'nt', reason='independent POSIX lock descriptions required')
def test_install_lock_is_held_during_check(root, cdn, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    class Blocked(Response):
        def read(self, size=-1):
            entered.set()
            assert release.wait(2)
            return super().read(size)
    cdn.publish(V1, BODY)
    cdn.files[f'releases/{V1}/{ASSET}'] = Blocked(BODY)
    monkeypatch.setattr(cli, '_INSTALL_LOCK_TIMEOUT', 0.03)
    installer = threading.Thread(target=cli.ensure_liveware_cli)
    installer.start()
    try:
        assert entered.wait(2)
        assert cli.resolve_liveware_path() is None
        fd = os.open(root / '.install.lock', os.O_RDWR)
        try:
            assert os.fstat(fd).st_mode & 0o777 == 0o600
            with pytest.raises(TimeoutError, match='install lock timed out'):
                cli._lock_install_file(fd)
        finally:
            os.close(fd)
    finally:
        release.set()
        installer.join(2)
    assert not installer.is_alive()
    assert cli.resolve_liveware_path() == str(root / V1 / 'liveware')


@pytest.mark.skipif(os.name == 'nt', reason='independent POSIX lock descriptions required')
def test_install_lock_timeout_skips_check(root, cdn, monkeypatch, caplog):
    monkeypatch.setattr(cli, '_INSTALL_LOCK_TIMEOUT', 0.03)
    fd = os.open(root / '.install.lock', os.O_RDWR | os.O_CREAT, 0o600)
    try:
        cli._lock_install_file(fd)
        cli.ensure_liveware_cli()
    finally:
        cli._lock_install_file(fd, release=True)
        os.close(fd)
    assert not cdn.calls
    assert 'install lock timed out' in caplog.text


def test_current_is_reread_after_acquiring_install_lock(root, cdn, monkeypatch):
    """Another process switched current while this one waited: no re-download."""
    cdn.publish(V1, BODY)
    lock = cli._lock_install_file

    def lock_after_other_install(fd, *, release=False):
        lock(fd, release=release)
        if not release:
            (root / V1).mkdir(exist_ok=True)
            (root / V1 / 'liveware').write_bytes(BODY)
            (root / V1 / 'liveware').chmod(0o755)
            cli._write_current(root, V1, sha(BODY))
    monkeypatch.setattr(cli, '_lock_install_file', lock_after_other_install)
    cli.ensure_liveware_cli()
    assert cdn.paths() == ['version.txt']
    assert cli.resolve_liveware_path() == str(root / V1 / 'liveware')


def test_resolve_memoizes_by_metadata(root, cdn, monkeypatch):
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    binary = root / V1 / 'liveware'
    original = cli.hashlib.file_digest
    hashes = []

    def digest(*args):
        hashes.append(1)
        return original(*args)
    monkeypatch.setattr(cli.hashlib, 'file_digest', digest)
    assert cli.resolve_liveware_path() == str(binary)
    assert cli.resolve_liveware_path() == str(binary)
    assert len(hashes) <= 1
    info = binary.stat()
    os.utime(binary, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
    count = len(hashes)
    assert cli.resolve_liveware_path() == str(binary)
    assert len(hashes) == count + 1


def test_path_wins_and_unsupported_platform_never_downloads(root, cdn, monkeypatch, caplog):
    monkeypatch.setattr(cli.shutil, 'which', lambda _: '/placeholder/liveware')
    cli.ensure_liveware_cli()
    assert cli.resolve_liveware_path() == 'liveware' and not cdn.calls
    monkeypatch.setattr(cli.shutil, 'which', lambda _: None)
    monkeypatch.setattr(cli, 'platform_assets', lambda: None)
    cli.ensure_liveware_cli()
    assert not cdn.calls and 'no liveware CLI build' in caplog.text
    assert cli.resolve_liveware_path() is None


def test_ensure_never_raises_on_install_failure(root, cdn, monkeypatch, caplog):
    cdn.publish(V1, BODY)
    monkeypatch.setattr(cli, '_download', lambda *_: (_ for _ in ()).throw(OSError('placeholder failure')))
    cli.ensure_liveware_cli()
    assert 'download skipped' in caplog.text and not (root / 'current.json').exists()


def test_access_time_change_during_hash_does_not_invalidate(root, monkeypatch):
    binary = root / 'liveware'
    binary.write_bytes(BODY)
    binary.chmod(0o755)
    real_stat = cli.Path.stat
    calls = {'n': 0}

    def bumping_stat(self, *args, **kwargs):
        info = real_stat(self, *args, **kwargs)
        if self == binary:
            calls['n'] += 1
            values = list(info)
            values[7] += calls['n']  # st_atime moves on every read, as with atime updates
            return os.stat_result(values, {
                name: getattr(info, name) for name in ('st_atime_ns', 'st_mtime_ns', 'st_ctime_ns')
            })
        return info

    monkeypatch.setattr(cli.Path, 'stat', bumping_stat)
    assert cli._verified_local(binary, sha(BODY), cached=False)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX rename semantics')
def test_external_same_size_same_mtime_replacement_is_rehashed(root, cdn):
    cdn.publish(V1, BODY)
    cli.ensure_liveware_cli()
    binary = root / V1 / 'liveware'
    assert cli.resolve_liveware_path() == str(binary)
    original = binary.stat()
    other = binary.with_name('swap')
    other.write_bytes(b'X' * len(BODY))  # same length, wrong bytes
    other.chmod(0o755)
    os.utime(other, ns=(original.st_atime_ns, original.st_mtime_ns))
    os.replace(other, binary)
    assert binary.stat().st_size == original.st_size
    assert binary.stat().st_mtime_ns == original.st_mtime_ns
    assert cli.resolve_liveware_path() is None


@pytest.mark.parametrize('tag', [None, 'v2026.8.31', 'v2026.9.11', 'v2026.9.21', 'v0.21.6', 'v0.22.5'])
def test_new_payload_passes_install_scanner(tmp_path, tag):
    import shutil
    import test_install_scan as scan
    from hermes_source import require_hermes_source
    source = require_hermes_source('tools/plugin_guard.py')
    scanner = source if tag is None else scan._pinned_scanner(source, tag, tmp_path / 'scanners')
    if scanner is None:
        pytest.skip('pinned scanner tag unavailable locally')
    tree = scan._copy_tracked_tree(tmp_path)
    assert tree is not None
    # Include allowlisted new tests even before the author stages them.
    for name in ('test_liveware_cli_pinning.py', 'test_credential_file_modes.py',
                 'test_refresh_redaction.py', 'test_token_refresh_s_fixes.py',
                 'test_liveware_intro_retry.py', 'test_liveware_skill_reseed.py'):
        shutil.copy2(Path(__file__).with_name(name), tree / 'tests' / name)
    result = scan._run_scan(scanner, tree)
    assert result is not None and not result['critical']
    if tag is None or tag in scan.HIGH_CLEAN_SCANNER_TAGS:
        assert not result['high']
