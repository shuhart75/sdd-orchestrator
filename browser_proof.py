"""Small, bounded checks for the browser evidence produced by Playwright."""
import json
import re
import struct
import zlib
from urllib.parse import urlsplit

from transport import _text


def page_url(content):
    text = _text(content)
    if text.lstrip().startswith(('[', '{')):
        try:
            obj = json.loads(text)
            text = _text(obj if isinstance(obj, list) else [obj]) or text
        except (ValueError, RecursionError):
            pass
    urls = set(re.findall(r'(?m)^[ \t]*(?:- )?Page URL:[ \t]*(\S+)', text.split('### Snapshot')[0]))
    return urls.pop() if len(urls) == 1 else None


def same_page(a, b):
    def parts(url):
        p = urlsplit(url)
        return p.scheme, p.netloc, p.path or '/', p.query, p.fragment
    try:
        return bool(a and b and parts(a) == parts(b))
    except (ValueError, TypeError, AttributeError):
        return False


def png_valid(path):
    """Check non-interlaced browser PNGs, including scanlines and chunk CRCs."""
    limit = 64 * 1024 * 1024
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return False
        with path.open('rb') as stream:
            if stream.read(8) != b'\x89PNG\r\n\x1a\n':
                return False
            header = False
            compressed = bytearray()
            while True:
                size, name = struct.unpack('>I4s', stream.read(8))
                if size > limit:
                    return False
                data = stream.read(size)
                if len(data) != size or stream.read(4) != struct.pack('>I', zlib.crc32(data, zlib.crc32(name))):
                    return False
                if name == b'IHDR' and not header:
                    w, h, depth, color, method, filt, interlace = struct.unpack('>IIBBBBB', data)
                    if not w or not h or depth != 8 or color not in (0, 2, 4, 6) or method or filt or interlace:
                        return False
                    stride = 1 + w * {0: 1, 2: 3, 4: 2, 6: 4}[color]
                    if stride * h > limit:
                        return False
                    header = True
                elif not header or name == b'IHDR':
                    return False
                elif name == b'IDAT':
                    compressed.extend(data)
                elif name == b'IEND':
                    if size or stream.read(1):
                        return False
                    decoder = zlib.decompressobj()
                    pixels = decoder.decompress(compressed, stride * h + 1)
                    return (decoder.eof and not decoder.unused_data and len(pixels) == stride * h
                            and max(pixels[::stride]) <= 4)
                elif name[:1].isupper() and name != b'PLTE':
                    return False
    except (OSError, struct.error, zlib.error):
        return False
