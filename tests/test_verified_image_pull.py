"""Transport integrity, bounded fallback, and Docker archive compatibility."""
import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('verified_pull', ROOT / 'scripts/pull_verified_image.py')
pull = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pull)
REVISION = 'a' * 40
TAG = 'muse2api-pull-ci:verified-fixture'


def digest(value):
    return 'sha256:' + hashlib.sha256(value).hexdigest()


class Stream(io.BytesIO):
    def __init__(self, value, start, end, total, status=206):
        super().__init__(value)
        self.status = status
        self.headers = {'Content-Range': f'bytes {start}-{end}/{total}',
                        'Content-Length': str(end - start + 1)}


def fixture():
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w') as archive:
        item = tarfile.TarInfo('transport-fixture.txt')
        value = b'unchanged registry layer\n'
        item.size = len(value)
        archive.addfile(item, io.BytesIO(value))
    layer = gzip.compress(raw.getvalue(), mtime=0)
    config = {'os': 'linux', 'architecture': 'amd64',
              'config': {'Cmd': ['/bin/false'], 'Env': ['FIXTURE=1'],
                         'Labels': {'org.opencontainers.image.revision': REVISION}},
              'rootfs': {'type': 'layers', 'diff_ids': [digest(raw.getvalue())]}}
    config_raw = json.dumps(config).encode()
    manifest = {'config': {'digest': digest(config_raw), 'size': len(config_raw)},
                'layers': [{'digest': digest(layer), 'size': len(layer),
                            'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip'}]}
    return layer, manifest, config_raw, config


class VerifiedPullTest(unittest.TestCase):
    def setUp(self):
        self.layer, self.manifest, self.config_raw, self.config = fixture()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def response(self, url, proxy, headers, timeout):
        start, end = map(int, headers['Range'].removeprefix('bytes=').split('-'))
        return Stream(self.layer[start:end + 1], start, end, len(self.layer))

    def archive(self):
        path = self.folder / 'image.tar'
        with patch.object(pull, 'response', side_effect=self.response), \
             patch.object(pull, 'RANGE_BYTES', 17):
            pull.download_archive(self.folder, path, 'fixture/image', self.manifest,
                                  self.config_raw, TAG, [None], {})
        return path

    def test_parallel_ranges_preserve_compressed_and_expanded_hashes(self):
        archive = self.archive()
        proof = pull.validate_archive(archive, self.manifest, self.config_raw, self.config, TAG)
        self.assertEqual(proof['verified_layer_count'], 1)
        self.assertEqual(proof['verified_compressed_layer_bytes'], len(self.layer))
        self.assertEqual(proof['verified_expanded_bytes'], 10240)

    def test_failed_route_falls_back_without_leaking_exception_or_proxy(self):
        calls = []
        def response(url, proxy, headers, timeout):
            calls.append(proxy)
            if proxy is None:
                raise OSError('signed-url-private-marker')
            return self.response(url, proxy, headers, timeout)
        output = io.StringIO()
        with patch.object(pull, 'response', side_effect=response), contextlib.redirect_stdout(output):
            proof = pull.download_layer('https://fixture', self.manifest['layers'][0],
                                        self.folder / 'layer', [None, 'https://proxy-private-marker'],
                                        {}, time.monotonic() + 10)
        self.assertEqual(calls, [None, 'https://proxy-private-marker'])
        self.assertEqual(proof['route_bytes'], {'proxy': len(self.layer)})
        self.assertEqual(proof['range_retries'], 1)
        self.assertNotIn('private-marker', output.getvalue())

    def test_unavailable_routes_have_a_finite_retry_budget(self):
        with patch.object(pull, 'response', side_effect=TimeoutError) as request, \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'all_bounded_layer_routes_failed'):
                pull.download_layer('https://fixture', self.manifest['layers'][0],
                                    self.folder / 'layer', [None, 'https://proxy'],
                                    {}, time.monotonic() + 10)
        self.assertEqual(request.call_count, 4)

    def test_transient_failure_on_both_routes_recovers_in_second_round(self):
        calls = []
        def response(url, proxy, headers, timeout):
            calls.append(proxy)
            if len(calls) <= 2:
                raise TimeoutError()
            return self.response(url, proxy, headers, timeout)
        with patch.object(pull, 'response', side_effect=response), \
             contextlib.redirect_stdout(io.StringIO()):
            proof = pull.download_layer('https://fixture', self.manifest['layers'][0],
                                        self.folder / 'layer', [None, 'https://proxy'],
                                        {}, time.monotonic() + 10)
        self.assertEqual(calls, [None, 'https://proxy', None])
        self.assertEqual(proof['range_retries'], 2)

    def test_wrong_ranges_encoding_and_lengths_are_rejected(self):
        cases = [(200, {}, 'layer_range_not_honored'),
                 (206, {'Content-Range': 'bytes 0-3/8'}, 'layer_content_range_mismatch'),
                 (206, {'Content-Encoding': 'gzip'}, 'layer_unexpected_content_encoding'),
                 (206, {'Content-Length': '9'}, 'layer_content_length_mismatch')]
        for status, headers, error in cases:
            with self.subTest(error=error):
                stream = Stream(b'abcd', 4, 7, 8, status)
                stream.headers.update(headers)
                with self.assertRaisesRegex(RuntimeError, error):
                    pull.validate_range_response(stream, 4, 7, 8)

    def test_short_and_oversized_range_bodies_are_rejected(self):
        for body in (b'ab', b'abcde'):
            with self.subTest(body=body), \
                 patch.object(pull, 'response', return_value=Stream(body, 0, 3, 4)):
                with self.assertRaisesRegex(RuntimeError, 'layer_range_length_mismatch'):
                    pull.read_range('https://fixture', None, {}, 0, 3, 4, time.monotonic() + 10)

    def test_corrupt_download_is_rejected_before_archive_or_docker_load(self):
        corrupt = bytes([self.layer[0] ^ 1]) + self.layer[1:]
        with patch.object(pull, 'response', return_value=Stream(corrupt, 0, len(corrupt)-1, len(corrupt))):
            with self.assertRaisesRegex(RuntimeError, 'downloaded_layer_digest_mismatch'):
                pull.download_layer('https://fixture', self.manifest['layers'][0],
                                    self.folder / 'layer', [None], {}, time.monotonic() + 10)

    def test_expired_budget_performs_no_network_request(self):
        with patch.object(pull, 'response') as request:
            with self.assertRaisesRegex(RuntimeError, 'image_download_budget_exhausted'):
                pull.download_layer('https://fixture', self.manifest['layers'][0],
                                    self.folder / 'layer', [None], {}, time.monotonic() - 1)
        request.assert_not_called()

    def test_archive_rejects_wrong_rootfs_and_config_revision(self):
        archive = self.archive()
        self.config['rootfs']['diff_ids'] = ['sha256:' + '0' * 64]
        with self.assertRaisesRegex(RuntimeError, 'image_archive_rootfs_digest_mismatch'):
            pull.validate_archive(archive, self.manifest, self.config_raw, self.config, TAG)
        with self.assertRaisesRegex(RuntimeError, 'image_config_revision_mismatch'):
            pull.validate_config(self.config_raw, self.manifest['config'], 'b' * 40)

    @unittest.skipUnless(os.environ.get('VERIFY_DOCKER_ARCHIVE') == '1', 'hosted runner only')
    def test_docker_load_retains_config_and_rootfs(self):
        archive = self.archive()
        pull.validate_archive(archive, self.manifest, self.config_raw, self.config, TAG)
        try:
            subprocess.run(['docker', 'load', '-i', str(archive)], check=True, capture_output=True)
            raw = subprocess.run(['docker', 'image', 'inspect', TAG], check=True,
                                 capture_output=True, text=True).stdout
            pull.verify_loaded_image(json.loads(raw)[0], self.config, REVISION)
        finally:
            subprocess.run(['docker', 'image', 'rm', TAG], capture_output=True)


if __name__ == '__main__':
    unittest.main()
