from io import BytesIO
import http.client
import json
import socket
import ssl
import unittest
import urllib.error
from unittest import mock

from PIL import Image, PngImagePlugin

from photos import HOSTS, PhotoPublisher, upload_context


class PhotoTests(unittest.TestCase):
    def setUp(self):
        encoded = BytesIO()
        info = PngImagePlugin.PngInfo()
        info.add_text('Private', 'private original metadata')
        Image.new('RGB', (600, 300), 'blue').save(encoded, format='PNG', pnginfo=info)
        self.photo = encoded.getvalue()
        self.url = 'https://sample-123.beacon.host/avatar.png'

    def response(self, opener, value, fallback=0):
        def serve(request, timeout):
            response = mock.MagicMock()
            result = response.__enter__.return_value
            if isinstance(request, str):
                result.headers.get_content_type.return_value = 'image/png'
                result.read.return_value = self.png if request == value else b'wrong image'
            else:
                self.png = request.data.split(b'Content-Type: image/png\r\n\r\n')[1].rsplit(b'\r\n--', 1)[0]
                if request.full_url == HOSTS[0][1]:
                    body = {'fileUrl': self.url if fallback else value}
                elif request.full_url == HOSTS[1][1]:
                    if fallback == 2:
                        raise urllib.error.URLError('unavailable')
                    body = {'downloadLink': value}
                else:
                    body = {'data': {'url': value, 'temporary': True}}
                result.read.return_value = json.dumps(body).encode()
            return response
        opener.return_value.open.side_effect = serve

    @mock.patch('photos.urllib.request.build_opener')
    @mock.patch('photos.time.monotonic')
    def test_upload_strips_metadata_and_caches_until_renewal(self, clock, opener):
        clock.return_value = 100
        self.response(opener, self.url)
        publisher = PhotoPublisher()
        self.assertEqual(publisher.publish(self.photo), self.url)
        request = opener.return_value.open.call_args_list[-2].args[0]
        self.assertEqual(request.full_url, HOSTS[0][1])
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(set(request.headers), {'Accept', 'Content-type'})
        self.assertIn(b'name="file"; filename="avatar.png"', request.data)
        self.assertNotIn(b'private original metadata', request.data)
        raw = request.data.split(b'Content-Type: image/png\r\n\r\n')[1].rsplit(b'\r\n--', 1)[0]
        with Image.open(BytesIO(raw)) as photo:
            self.assertEqual(photo.size, (512, 256))
            self.assertEqual(set(photo.info), {'Upload'})
            self.assertRegex(photo.info['Upload'], r'^[a-f0-9]{32}$')
        publisher.publish(self.photo)
        self.assertEqual(opener.return_value.open.call_count, 2)
        clock.return_value += 23 * 3600
        publisher.publish(self.photo)
        self.assertEqual(opener.return_value.open.call_count, 4)
        renewed = opener.return_value.open.call_args_list[-2].args[0].data.split(b'Content-Type: image/png\r\n\r\n')[1].rsplit(b'\r\n--', 1)[0]
        self.assertNotEqual(raw, renewed)

    def test_only_uploads_first_photo_after_local_consent_and_image_selection(self):
        publisher = PhotoPublisher()
        members = [{'name': 'Alex', 'avatar': 'cloud:photo', 'photo': self.photo},
                   {'name': 'Sam', 'avatar': 'cloud:other', 'photo': b'other'}]
        with mock.patch.object(publisher, 'publish', return_value=self.url) as publish:
            self.assertIs(publisher.for_activity(members, {'large_image': '{avatar}'}, False), members)
            self.assertIs(publisher.for_activity(members, {}, True), members)
            self.assertEqual(publisher.for_activity([], {'large_image': '{avatar}'}, True), [])
            public = [{**members[0], 'avatar': 'https://example.com/photo.png'}]
            self.assertIs(publisher.for_activity(public, {'large_image': '{avatar}'}, True), public)
            publish.assert_not_called()
            result = publisher.for_activity(members, {'small_image': '{avatar}'}, True)
            publish.assert_called_once_with(self.photo)
            self.assertEqual(result[0]['avatar'], self.url)
            self.assertEqual(members[0]['avatar'], 'cloud:photo')
            self.assertEqual(result[1], members[1])

    @mock.patch('photos.urllib.request.build_opener')
    @mock.patch('photos.time.monotonic', return_value=100)
    def test_invalid_response_backs_off_and_recovers(self, clock, opener):
        self.response(opener, 'https://other.example/photo.png')
        publisher = PhotoPublisher()
        with self.assertRaises(ValueError):
            publisher.publish(self.photo)
        with self.assertRaises(ValueError):
            publisher.publish(self.photo)
        self.assertEqual(opener.return_value.open.call_count, 3)
        clock.return_value += 300
        self.response(opener, self.url)
        self.assertEqual(publisher.publish(self.photo), self.url)

    @mock.patch('photos.urllib.request.build_opener')
    def test_invalid_photo_never_uploads(self, opener):
        with self.assertRaises(ValueError):
            PhotoPublisher().publish(b'not an image')
        opener.assert_not_called()

    @mock.patch('photos.urllib.request.build_opener')
    @mock.patch('photos.time.monotonic', return_value=100)
    def test_failures_keep_specific_reason_during_backoff(self, clock, opener):
        cases = (
            (urllib.error.HTTPError(HOSTS[0][1], 403, 'secret response', {}, None), 'HTTP 403'),
            (urllib.error.HTTPError(HOSTS[0][1], 429, 'secret response', {}, None), 'HTTP 429'),
            (urllib.error.HTTPError(HOSTS[0][1], 503, 'secret response', {}, None), 'HTTP 503'),
            (urllib.error.URLError(ssl.SSLCertVerificationError(1, 'secret response')), 'CA certificates'),
            (urllib.error.URLError(socket.gaierror(-2, 'secret response')), 'DNS'),
            (urllib.error.URLError(TimeoutError('secret response')), 'timed out'),
            (urllib.error.URLError(ssl.SSLError('secret response')), 'HTTPS connection'),
            (urllib.error.URLError('secret response'), 'firewall or proxy'),
            (http.client.IncompleteRead(b'secret response'), 'firewall or proxy'),
        )
        for error, expected in cases:
            with self.subTest(expected=expected):
                opener.reset_mock()
                opener.return_value.open.side_effect = error
                publisher = PhotoPublisher()
                with self.assertRaisesRegex(ValueError, expected) as first:
                    publisher.publish(self.photo)
                self.assertNotIn('secret response', str(first.exception))
                with self.assertRaises(ValueError) as retry:
                    publisher.publish(self.photo)
                self.assertEqual(str(retry.exception), str(first.exception))
                self.assertEqual(opener.return_value.open.call_count, 3)

    @mock.patch('photos.urllib.request.build_opener')
    @mock.patch('photos.time.monotonic', return_value=100)
    def test_fallback_upload_and_cache_expiration(self, clock, opener):
        urls = ('https://d.tmpfile.link/public/2026-12-29/b9ff3f27-c840-4451-a243-f64dc79f6d2c/avatar.png',
                'https://img.pixelvault.dev/anonymous/anon_abcdef123.png')
        for index, url in enumerate(urls, 1):
            with self.subTest(url=url):
                opener.reset_mock()
                self.response(opener, url, index)
                publisher = PhotoPublisher()
                self.assertEqual(publisher.publish(self.photo), url)
                calls = opener.return_value.open.call_args_list
                self.assertEqual(calls[-2].args[0].full_url, HOSTS[index][1])
                self.assertEqual(calls[-1].args[0], url)
                count = len(calls)
                clock.return_value += HOSTS[index][3] * 3600 - 1
                self.assertEqual(publisher.publish(self.photo), url)
                self.assertEqual(len(calls), count)
                clock.return_value += 1
                self.assertEqual(publisher.publish(self.photo), url)
                self.assertEqual(len(calls), count * 2)

    @mock.patch('photos.urllib.request.build_opener')
    def test_host_rejection_and_invalid_json_are_reported_without_response_contents(self, opener):
        for body, expected in ((b'<html>secret response</html>', 'invalid response'),
                               (b'{"success":false,"errorcode":123,"description":"secret response"}', 'invalid response'),
                               (b'x' * 4097, 'oversized response')):
            with self.subTest(expected=expected):
                opener.return_value.open.return_value.__enter__.return_value.read.return_value = body
                with self.assertRaisesRegex(ValueError, expected) as error:
                    PhotoPublisher().publish(self.photo)
                self.assertNotIn('secret response', str(error.exception))

    @mock.patch('photos.sys.platform', 'linux')
    @mock.patch('photos.Path.is_file', side_effect=lambda: True)
    @mock.patch('photos.ssl.create_default_context')
    def test_linux_loads_distro_certificates_when_bundled_paths_are_absent(self, create, exists):
        context = create.return_value
        context.cert_store_stats.return_value = {'x509_ca': 0}
        context.load_verify_locations.side_effect = [OSError('bad bundle'), None]
        self.assertIs(upload_context(), context)
        self.assertEqual(context.load_verify_locations.call_args_list, [
            mock.call(cafile='/etc/ssl/certs/ca-certificates.crt'),
            mock.call(cafile='/etc/pki/tls/certs/ca-bundle.crt')])

    def test_tls_verification_is_preserved(self):
        context = upload_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        with mock.patch('photos.ssl.create_default_context', return_value=context), \
                mock.patch('photos.Path.is_file') as exists:
            upload_context()
            exists.assert_not_called()


if __name__ == '__main__':
    unittest.main()
