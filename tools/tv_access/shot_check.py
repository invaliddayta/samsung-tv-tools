#!/usr/bin/env python3
"""Warn when a tv-shot PNG is almost entirely black or transparent.

The compositor capture leaves out protected video, live TV and HDMI inputs, so
screenshots of them come out empty. Standard library only. A PNG this cannot
read is never reported as empty, and the exit status is always 0.
"""
import struct
import sys
import zlib

DARK = 24  # channel values up to this count as black (RGB) or transparent (alpha)
BRIGHT = 231  # channel values above this count as white (RGB)
UNIFORM_TOL = 8  # per-channel tolerance for near-uniform solid-color frames
CONTENT_SHARE = 0.02  # an image with less visible/varied content than this is "empty"
MAX_PIXELS = 8192 * 8192
VISIBLE = bytes(value > DARK for value in range(256))
TRANSPARENT = bytes(value <= DARK for value in range(256))
NOT_BRIGHT = bytes(value <= BRIGHT for value in range(256))
WARNING = ('tv-shot: warning: the screenshot is almost entirely black or transparent. '
           'Protected video, live TV and HDMI inputs are not captured; '
           'try again on Home or Settings.')


def read_png(data):
    """Return (width, height, bytes per pixel, scanlines) or None if unsupported."""
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    pos, header, idat = 8, None, []
    while pos + 12 <= len(data):
        size, kind = struct.unpack('>I4s', data[pos:pos + 8])
        if kind == b'IHDR' and size == 13:
            header = struct.unpack('>2I5B', data[pos + 8:pos + 21])
        elif kind == b'IDAT':
            idat.append(data[pos + 8:pos + 8 + size])
        elif kind == b'IEND':
            break
        pos += 12 + size
    if header is None:
        return None
    width, height, depth, colour, _, _, interlace = header
    # tv-shot captures are 8-bit RGBA; RGB is cheap to support as well.
    if depth != 8 or colour not in (2, 6) or interlace or not 0 < width * height <= MAX_PIXELS:
        return None
    bpp = 3 if colour == 2 else 4
    expected = height * (width * bpp + 1)
    raw = zlib.decompressobj().decompress(b''.join(idat), expected)
    if len(raw) != expected:
        return None
    return width, height, bpp, raw


def unfilter(kind, line, prev, bpp):
    """Undo one PNG scanline filter (PNG specification, section 9)."""
    row = bytearray(line)
    if kind == 1:
        for i in range(bpp, len(row)):
            row[i] = (row[i] + row[i - bpp]) & 255
    elif kind == 2:
        for i in range(len(row)):
            row[i] = (row[i] + prev[i]) & 255
    elif kind == 3:
        for i in range(len(row)):
            left = row[i - bpp] if i >= bpp else 0
            row[i] = (row[i] + ((left + prev[i]) >> 1)) & 255
    elif kind == 4:
        for i in range(len(row)):
            a = row[i - bpp] if i >= bpp else 0
            b, c = prev[i], prev[i - bpp] if i >= bpp else 0
            pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
            row[i] = (row[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
    elif kind:
        raise ValueError(f'invalid PNG filter type {kind}')
    return row


def scanlines(width, height, bpp, raw):
    """Yield decoded rows. Uniform areas are cheap: the same filtered input on
    top of the same previous row decodes to that row again."""
    stride = width * bpp
    prev, before, last = bytes(stride), None, None
    for y in range(height):
        start = y * (stride + 1)
        current = raw[start], raw[start + 1:start + 1 + stride]
        row = prev if current == last and prev == before else unfilter(*current, prev, bpp)
        yield row
        before, prev, last = prev, row, current


def visible_pixels(row, bpp):
    """Count pixels that are neither black nor (for RGBA) transparent."""
    colour = 0
    for channel in range(3):
        colour |= int.from_bytes(row[channel::bpp].translate(VISIBLE), 'big')
    if bpp == 4:
        colour &= int.from_bytes(row[3::4].translate(VISIBLE), 'big')
    return bin(colour).count('1')


def _opaque_pixels(row, bpp, width):
    if bpp != 4:
        return width
    return bin(int.from_bytes(row[3::4].translate(VISIBLE), 'big')).count('1')


def _non_white_pixels(row, bpp):
    """Count pixels that are NOT opaque near-white."""
    non_white = 0
    for channel in range(3):
        non_white |= int.from_bytes(row[channel::bpp].translate(NOT_BRIGHT), 'big')
    if bpp == 4:
        # Transparent pixels are not opaque white.
        non_white |= int.from_bytes(row[3::4].translate(TRANSPARENT), 'big')
    return bin(non_white).count('1')


def _diff_from_ref_pixels(row, bpp, ref_tables):
    """Count pixels differing by > UNIFORM_TOL from the reference pixel in any channel."""
    diff = 0
    for channel in range(bpp):
        diff |= int.from_bytes(row[channel::bpp].translate(ref_tables[channel]), 'big')
    return bin(diff).count('1')


def inspect_png(data):
    """Inspect a PNG capture for blank/protected DRM frames (transparent, black, white, or uniform).

    Returns a dict with keys:
      width, height, bpp, blank_frame, blank_reason, visible_fraction, warning
    or None if the PNG cannot be decoded.
    """
    try:
        png = read_png(data)
        if png is None:
            return None
        width, height, bpp, raw = png
        total = width * height
        limit = total * CONTENT_SHARE
        vis_total = 0
        opaque_total = 0
        non_white_total = 0
        diff_total = 0
        ref_tables = None
        last = None
        row_stats = (0, 0, 0, 0)
        rows_seen = 0
        for row in scanlines(width, height, bpp, raw):
            rows_seen += 1
            if ref_tables is None:
                ref = tuple(row[:bpp])
                ref_tables = [
                    bytes(abs(v - ref[c]) > UNIFORM_TOL for v in range(256))
                    for c in range(bpp)
                ]
            if row is not last:
                v_cnt = visible_pixels(row, bpp)
                o_cnt = _opaque_pixels(row, bpp, width)
                nw_cnt = _non_white_pixels(row, bpp)
                d_cnt = _diff_from_ref_pixels(row, bpp, ref_tables)
                row_stats = (v_cnt, o_cnt, nw_cnt, d_cnt)
                last = row
            vis_total += row_stats[0]
            opaque_total += row_stats[1]
            non_white_total += row_stats[2]
            diff_total += row_stats[3]
            # Early exit once the frame has clearly crossed all content thresholds.
            if vis_total >= limit and non_white_total >= limit and diff_total >= limit:
                return {
                    'width': width,
                    'height': height,
                    'bpp': bpp,
                    'blank_frame': False,
                    'blank_reason': None,
                    'visible_fraction': round(vis_total / (rows_seen * width), 4),
                    'warning': None,
                }
        vis_frac = vis_total / total
        opaque_frac = opaque_total / total
        non_white_frac = non_white_total / total
        diff_frac = diff_total / total
        blank_reason = None
        warning = None
        if vis_total < limit:
            if bpp == 4 and opaque_frac < CONTENT_SHARE:
                blank_reason = 'transparent'
                warning = (
                    f'blank/transparent capture ({vis_frac * 100:.1f}% visible); '
                    'protected DRM video plane, live TV, or HDMI input is not captured by the compositor'
                )
            else:
                blank_reason = 'black'
                warning = (
                    f'blank/black capture ({vis_frac * 100:.1f}% visible); '
                    'protected DRM video plane, live TV, or HDMI input is not captured by the compositor'
                )
        elif non_white_total < limit:
            blank_reason = 'white'
            warning = (
                f'blank/white capture ({(1.0 - non_white_frac) * 100:.1f}% white); '
                'protected DRM video plane or blank overlay may be active'
            )
        elif diff_total < limit:
            blank_reason = 'uniform'
            warning = (
                f'blank/uniform capture ({(1.0 - diff_frac) * 100:.1f}% single color); '
                'protected DRM video plane or empty layer may be active'
            )
        return {
            'width': width,
            'height': height,
            'bpp': bpp,
            'blank_frame': blank_reason is not None,
            'blank_reason': blank_reason,
            'visible_fraction': round(vis_frac, 4),
            'warning': warning,
        }
    except (ValueError, struct.error, zlib.error):
        return None


def mostly_empty(data):
    """True if under CONTENT_SHARE of pixels are visible, None if unreadable."""
    try:
        png = read_png(data)
        if png is None:
            return None
        width, height, bpp, raw = png
        limit, seen, last = width * height * CONTENT_SHARE, 0, None
        for row in scanlines(width, height, bpp, raw):
            if row is not last:
                count, last = visible_pixels(row, bpp), row
            seen += count
            if seen >= limit:
                return False  # stop early: most screenshots have content near the top
        return True
    except (ValueError, struct.error, zlib.error):
        return None


def main(argv):
    if len(argv) != 2:
        print('Usage: shot_check.py IMAGE.png', file=sys.stderr)
        return 0
    try:
        with open(argv[1], 'rb') as image:
            data = image.read()
    except OSError:
        return 0
    if mostly_empty(data):
        print(WARNING, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
