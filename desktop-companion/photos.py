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

UPLOAD_URL = 'https://uguu.se/upload'
BACKUP_UPLOAD_URL = 'https://litterbox.catbox.moe/resources/internals/api.php'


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


def upload_error(error, host='Uguu'):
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
            errors = []
            for host in ('uguu', 'litterbox'):
                try:
                    boundary = uuid.uuid4().hex
                    parts = []
                    if host == 'litterbox':
                        for name, value in (('reqtype', 'fileupload'), ('time', '1h')):
                            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
                    field = 'files[]' if host == 'uguu' else 'fileToUpload'
                    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="avatar.png"\r\nContent-Type: image/png\r\n\r\n'.encode() + encoded.getvalue() + b'\r\n')
                    parts.append(f'--{boundary}--\r\n'.encode())
                    request = urllib.request.Request(UPLOAD_URL if host == 'uguu' else BACKUP_UPLOAD_URL, data=b''.join(parts), headers={
                        'Content-Type': 'multipart/form-data; boundary=' + boundary,
                        'User-Agent': 'Sparklecat-Discord-Companion'})
                    with opener.open(request, timeout=20) as response:
                        body = response.read(4097)
                    if len(body) > 4096:
                        raise ValueError('Photo host returned an oversized response.')
                    if host == 'uguu':
                        try:
                            result = json.loads(body)
                        except (ValueError, UnicodeError):
                            raise ValueError('Uguu returned an invalid response.') from None
                        if isinstance(result, dict) and result.get('success') is False:
                            code = result.get('errorcode')
                            detail = f' (code {code})' if type(code) is int else ''
                            raise ValueError('Uguu rejected the photo' + detail + '.')
                        files = result.get('files') if isinstance(result, dict) and result.get('success') is True else None
                        url = files[0].get('url') if isinstance(files, list) and len(files) == 1 and isinstance(files[0], dict) else None
                        valid = isinstance(url, str) and re.fullmatch(r'https://[a-z0-9-]+\.uguu\.se/[a-zA-Z0-9_-]{6,64}\.png', url)
                    else:
                        try:
                            url = body.decode('ascii').strip()
                        except UnicodeError:
                            raise ValueError('Litterbox returned an invalid response.') from None
                        valid = re.fullmatch(r'https://(?:files|litter)\.catbox\.moe/[a-zA-Z0-9_-]{1,64}\.png', url)
                    if not valid:
                        raise ValueError('Photo host did not return a valid image link.')
                    self.cache[digest] = (url, now + (150 if host == 'uguu' else 50) * 60)
                    self.retry_after = 0
                    self.last_error = ''
                    return url
                except (OSError, ValueError, http.client.HTTPException) as error:
                    errors.append(upload_error(error, 'Uguu' if host == 'uguu' else 'Litterbox'))
            raise ValueError(' '.join(errors))

        except (OSError, ValueError, http.client.HTTPException) as error:
            self.retry_after = now + 5 * 60
            self.last_error = str(error) + ' Retrying automatically; text presence is still active.'
            raise ValueError(self.last_error) from None
