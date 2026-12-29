"""Opt-in temporary hosting for Discord activity photos."""
import hashlib
import http.client
from io import BytesIO
import json
from pathlib import Path
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid

from PIL import Image, PngImagePlugin

# Name, endpoint, direct image pattern, cache lifetime in hours.
HOSTS = (
    ('Beacon', 'https://beacon.host/v1/upload', r'https://[a-z0-9-]{3,63}\.beacon\.host/avatar\.png', 23),
    ('Tmpfile', 'https://tmpfile.link/api/upload',
     r'https://d\.tmpfile\.link/public/[0-9-]{10}/[a-f0-9-]{36}/avatar\.png', 6 * 24),
    ('PixelVault', 'https://api.pixelvault.dev/v1/images',
     r'https://img\.pixelvault\.dev/anonymous/anon_[a-zA-Z0-9_-]{6,64}\.png', 29 * 24),
)


def image_url(host, pattern, body):
    if len(body) > 4096:
        raise ValueError(f'{host} returned an oversized response.')
    try:
        result = json.loads(body)
        if host == 'PixelVault':
            url = result['data']['url'] if result['data']['temporary'] is True else None
        else:
            url = result['fileUrl' if host == 'Beacon' else 'downloadLink']
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ValueError(f'{host} returned an invalid response.') from None
    if not isinstance(url, str) or not re.fullmatch(pattern, url):
        raise ValueError(f'{host} did not return a valid image link.')
    return url


def upload_context():
    context = ssl.create_default_context()
    # Bundled OpenSSL uses Ubuntu's paths, which are absent on some Linux distros.
    if sys.platform.startswith('linux') and not context.cert_store_stats()['x509_ca']:
        for path in ('/etc/ssl/certs/ca-certificates.crt', '/etc/pki/tls/certs/ca-bundle.crt',
                     '/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem', '/etc/ssl/cert.pem'):
            if Path(path).is_file():
                try:
                    context.load_verify_locations(cafile=path)
                    break
                except OSError:
                    continue
    return context


def upload_error(error, host):
    if isinstance(error, urllib.error.HTTPError):
        if error.code == 429:
            return f'{host} is rate limiting uploads (HTTP 429).'
        if error.code == 403:
            return f'{host} refused the upload (HTTP 403). Check your VPN or proxy, or try another network.'
        return f'{host} returned HTTP {error.code}.'
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        return f"Could not verify {host}'s HTTPS certificate. Check your system's CA certificates and clock."
    if isinstance(reason, socket.gaierror):
        return f'Could not resolve {host}. Check your connection or DNS.'
    if isinstance(reason, TimeoutError):
        return f'The photo upload to {host} timed out.'
    if isinstance(reason, ssl.SSLError):
        return f'The HTTPS connection to {host} failed.'
    if isinstance(error, ValueError):
        return str(error)
    return f'Could not reach {host}. Check your connection, firewall or proxy.'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('Photo host redirected the upload.')


class PhotoPublisher:
    def __init__(self):
        self.cache = {}
        self.retry_after = 0
        self.last_error = ''

    def for_activity(self, members, presence, enabled):
        if not enabled or not members or not any('{avatar}' in presence.get(key, '') for key in ('large_image', 'small_image')):
            return members
        first = members[0]
        if first.get('avatar', '').startswith('https://'):
            return members
        if not first.get('photo'):
            raise ValueError('The first fronter has no available photo. Sync Plural Star and try again.')
        return [{**first, 'avatar': self.publish(first['photo'])}, *members[1:]]

    def publish(self, raw):
        if not isinstance(raw, bytes) or len(raw) > 30 * 1024 * 1024:
            raise ValueError('Invalid profile photo.')
        digest = hashlib.sha256(raw).digest()
        now = time.monotonic()
        self.cache = {key: item for key, item in self.cache.items() if item[1] > now}
        if digest in self.cache:
            return self.cache[digest][0]
        if now < self.retry_after:
            raise ValueError(self.last_error)
        try:
            with Image.open(BytesIO(raw)) as source:
                source.seek(0)
                source.thumbnail((512, 512))
                # A fresh image strips metadata and uses only the first animation frame.
                image = Image.new('RGBA', source.size)
                image.paste(source.convert('RGBA'))
        except (OSError, ValueError, Image.DecompressionBombError):
            raise ValueError('The profile photo could not be read as an image.') from None
        try:
            encoded = BytesIO()
            info = PngImagePlugin.PngInfo()
            # Distinct uploads prevent host deduplication from returning an expiring link.
            info.add_text('Upload', uuid.uuid4().hex)
            image.save(encoded, format='PNG', pnginfo=info)
            opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=upload_context()))
            opener.addheaders = [('User-Agent', 'Sparklecat-Discord-Companion')]
            errors = []
            boundary = uuid.uuid4().hex
            png = encoded.getvalue()
            data = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="avatar.png"\r\n'
                    'Content-Type: image/png\r\n\r\n').encode() + png + f'\r\n--{boundary}--\r\n'.encode()
            for host, endpoint, pattern, hours in HOSTS:
                try:
                    request = urllib.request.Request(endpoint, data=data, headers={
                        'Content-Type': 'multipart/form-data; boundary=' + boundary,
                        'Accept': 'application/json'})
                    with opener.open(request, timeout=10) as response:
                        url = image_url(host, pattern, response.read(4097))
                    # An upload can succeed even when its public link serves an error page.
                    with opener.open(url, timeout=6) as response:
                        if response.headers.get_content_type() != 'image/png' or response.read(len(png) + 1) != png:
                            raise ValueError(f'{host} did not serve the uploaded PNG.')
                    self.cache[digest] = (url, now + hours * 3600)
                    self.retry_after = 0
                    self.last_error = ''
                    return url
                except (OSError, ValueError, http.client.HTTPException) as error:
                    errors.append(upload_error(error, host))
            raise ValueError(' '.join(errors))

        except (OSError, ValueError, http.client.HTTPException) as error:
            self.retry_after = now + 5 * 60
            self.last_error = str(error) + ' Retrying automatically; text presence is still active.'
            raise ValueError(self.last_error) from None
