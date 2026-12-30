"""Read Windows' DSDT copy. Recognize only Blade Intel AML data, never run AML."""
import ctypes as C
from ctypes import wintypes as W
from hashlib import sha256


# SHA-256 of FieldOp including its PkgLength, immediately after the region.
# This pins offsets independently of POST relocation and unrelated DSDT changes.
# Sources: bios/analysis/SO6100_v0108 and SO6120_v0300, SO6120_v0401.
_LAYOUT = {
    'SO6100': {
        'GNVS': ('ea88e42aee35d9000cf528e369aa3777cfabcf9dcd3a42ffc3400901f2172ea7',
                 {'P1PE': (0xA43, 4), 'P1PP': (0xA47, 1),
                  'P1RE': (0xA48, 4), 'P1RP': (0xA4C, 1)}),
        'SANV': ('ba7d931617618fec6b0f05db85c136cc2995f06683f4e8652efe75172c828d69',
                 {'HRG0': (0x8B, 4), 'HRA0': (0x8F, 1),
                  'PWG0': (0x91, 4), 'PWA0': (0x95, 1)}),
        'PNVA': ('ba5054380a0db23c17ca777b510e506dd61d625723b2cb4dd58a0825658efe62',
                 {'SBRG': (0x9C, 4)}),
    },
    'SO6120': {
        'TPNV': ('6bacd935e28778f1255aa6c0840aaf640cc868979d7928d8ea40150b7f9c15e7',
                 {'P0DL': (0x3A, 2), 'P1SN': (0x3C, 1),
                  'TPWG': (0x44, 4), 'TPWP': (0x48, 1),
                  'TRSG': (0x49, 4), 'TRSP': (0x4D, 1),
                  'DRPD': (0x5D, 1), 'DRPF': (0x5E, 1)}),
        'PNVA': ('1b095aca663efa362867462b81e4cda4e91c7970a81b2e3862b4e13bec88fa7d',
                 {'SBRG': (0x118, 8)}),
    },
}
_GPCS = {
    'SO6100': 'a0e0b2b70b5886fdf1534bdf0129b651b2228963e488441392020aafef9e0f42',
    'SO6120': 'd01e8f9ecbbd857c64cb98664a094b38990f8165377bd0af5af461f386f70a63',
}
_REGIONS = {'SANV': ('SANB', 'SANL'), 'GNVS': ('GNVB', 'GNVL'),
            'TPNV': ('TPNB', 'TPNL'), 'PNVA': ('PNVB', 'PNVL')}
_MAX_SIZE = 4 * 1024 * 1024


def read_dsdt():
    get = C.WinDLL('kernel32', use_last_error=True).GetSystemFirmwareTable
    get.argtypes = [W.DWORD, W.DWORD, C.c_void_p, W.DWORD]
    get.restype = W.UINT
    provider = int.from_bytes(b'ACPI', 'big')
    table_id = int.from_bytes(b'DSDT', 'little')
    length = get(provider, table_id, None, 0)
    if not 36 <= length <= _MAX_SIZE:
        raise ValueError('dsdt_unavailable')
    buf = C.create_string_buffer(length)
    if get(provider, table_id, buf, length) != length:
        raise ValueError('dsdt_read_failed')
    return buf.raw


def _unique(data, marker):
    pos = data.find(marker, 36)
    if pos < 0 or data.find(marker, pos + 1) >= 0:
        raise ValueError('missing_or_ambiguous')
    return pos


def _integer(data, pos):
    op = data[pos]
    if op in (0, 1):
        return op, pos + 1
    size = {0x0A: 1, 0x0B: 2, 0x0C: 4, 0x0E: 8}.get(op)
    if not size or pos + size >= len(data):
        raise ValueError('invalid_integer')
    return int.from_bytes(data[pos+1:pos+1+size], 'little'), pos + 1 + size


def _operand(data, pos, name):
    if not data.startswith(name.encode('ascii'), pos):
        value, end = _integer(data, pos)
        return value, end, 'literal'
    # NameOp and its referenced initializer. SANB/SANL are not adjacent to SANV.
    start = _unique(data, b'\x08' + name.encode('ascii'))
    if not 5 <= pos - start <= 128:
        raise ValueError('unexpected_name_location')
    value, _ = _integer(data, start + 5)
    return value, pos + 4, name


def _bounds(data, pos):
    """AML PkgLength includes its own bytes, excluding the opcode."""
    lead = data[pos]
    extra = lead >> 6
    size = lead & (0x0F if extra else 0x3F)
    for i in range(extra):
        size |= data[pos + 1 + i] << (4 + 8 * i)
    if size <= extra + 1 or pos + size > len(data):
        raise ValueError('invalid_package')
    return pos + 1 + extra, pos + size


def _region(data, board, name):
    marker = b'\x5b\x80' + name.encode('ascii')
    start = _unique(data, marker)
    if data[start+6] != 0:  # SystemMemory
        raise ValueError('wrong_address_space')
    bname, lname = _REGIONS[name]
    base, pos, source = _operand(data, start + 7, bname)
    length, pos, _ = _operand(data, pos, lname)
    info = dict(source=source, base=base, length=length, status='metadata_only')
    if base == 0xFFFF0000 or length == 0xAA55:
        info.update(status='placeholder', base=None)
    elif not (0x100000 <= base < base + length <= 0xE0000000 and length <= 0x10000):
        info.update(status='invalid_range', base=None)
    elif name in _LAYOUT[board]:
        digest, fields = _LAYOUT[board][name]
        if not data.startswith(b'\x5b\x81', pos):
            raise ValueError('missing_field')
        _, end = _bounds(data, pos + 2)
        if sha256(data[pos:end]).hexdigest() != digest:
            info['status'] = 'unknown_field_layout'
        elif max(offset + width for offset, width in fields.values()) > length:
            info['status'] = 'short_region'
        else:
            info['status'] = 'verified'
    return info


def _package(data, pos):
    if data[pos] != 0x12:
        return _integer(data, pos)
    pos, end = _bounds(data, pos + 1)
    count = data[pos]
    pos += 1
    items = []
    for _ in range(count):
        item, pos = _package(data, pos)
        items.append(item)
    if pos != end:
        raise ValueError('package_size_mismatch')
    return tuple(items), end


def _groups(data, board):
    start = _unique(data, b'\x08GPCS\x12')
    _, end = _bounds(data, start + 6)
    # Pin the entire static package before recursive decoding. Never accept
    # offsets supplied through a settings file or a user-provided report.
    if sha256(data[start:end]).hexdigest() != _GPCS[board]:
        raise ValueError('unrecognized_gpcs')
    if board == 'SO6120':
        _unique(data, b'\x14\x0bGDSC\x00\xa4GPCS')
    return _package(data, start + 5)[0]


def inspect_dsdt(data, board):
    """Return JSON metadata and a separate, verified GPIO descriptor tuple."""
    if not 36 <= len(data) <= _MAX_SIZE or data[:4] != b'DSDT':
        raise ValueError('invalid_dsdt')
    if len(data) != int.from_bytes(data[4:8], 'little') or sum(data) & 255:
        raise ValueError('dsdt_length_or_checksum')
    meta = {'length': len(data), 'sha256': sha256(data).hexdigest(), 'regions': {}}
    if board not in _LAYOUT:
        return meta, None
    for name in _REGIONS:
        try:
            info = _region(data, board, name)
        except (IndexError, ValueError) as exc:
            info = {'status': str(exc) if isinstance(exc, ValueError) else 'truncated'}
        meta['regions'][name] = info
    verified = [r for r in meta['regions'].values() if r['status'] == 'verified']
    for a in verified:
        for b in verified:
            if a is not b and a['base'] < b['base'] + b['length'] and b['base'] < a['base'] + a['length']:
                a['status'] = b['status'] = 'overlapping_regions'
    try:
        groups = _groups(data, board)
        meta['gpio_table'] = 'verified'
    except (IndexError, ValueError):
        groups = None
        meta['gpio_table'] = 'unknown_layout'
    return meta, groups
