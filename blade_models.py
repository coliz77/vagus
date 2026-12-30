"""Razer Blade 16 (2024-2026) hardware identity registry for onboard HID endpoints."""

RAZER_VID = 0x1532
COOLING_PAD_PID = 0x0F43
BLADE_USAGE_PAGE = 1
BLADE_USAGE = 2
FEATURE_REPORT_LENGTH = 91

BLADE_MODELS = (
    {
        'model_id': 'blade16_2025',
        'display_name': 'Razer Blade 16',
        'year': 2025,
        'baseboard': 'SO6110',
        'sku_prefix': 'RZ09-0528',
        'product_id': 0x02C6,
        'verified': True,
        'allow_vid_probe': False,
    },
    {
        'model_id': 'blade16_2024',
        'display_name': 'Razer Blade 16 (2024)',
        'year': 2024,
        'baseboard': 'SO6100',
        'sku_prefix': 'RZ09-0510',
        'product_id': 0x02B7,
        'verified': False,
        'allow_vid_probe': False,
    },
    {
        'model_id': 'blade16_2026',
        'display_name': 'Razer Blade 16 (2026)',
        'year': 2026,
        'baseboard': 'SO6120',
        'sku_prefix': 'RZ09-0581',
        'product_id': None,
        'verified': False,
        'allow_vid_probe': True,
    },
)

_MODEL_BY_PID = {
    entry['product_id']: entry
    for entry in BLADE_MODELS
    if entry.get('product_id') is not None
}


def known_blade_pids():
    """Return known Blade laptop EC/HID product IDs."""
    return frozenset(_MODEL_BY_PID)


def format_device_id(vendor_id, product_id):
    return f'{int(vendor_id):04X}:{int(product_id):04X}'


def format_device_label(model, vendor_id, product_id):
    dev_id = format_device_id(vendor_id, product_id)
    name = (model or {}).get('display_name') or 'Razer Blade'
    return f'{name} · {dev_id}'


def match_smbios_model(smbios):
    """Match a Razer Blade model entry from parsed SMBIOS tables, or None."""
    if not isinstance(smbios, dict):
        return None
    system = smbios.get('system') or {}
    board = smbios.get('board') or {}
    mfg = str(system.get('manufacturer') or '').strip().casefold()
    if mfg != 'razer':
        return None
    board_prod = str(board.get('product') or '').strip().casefold()
    sku = str(system.get('sku') or '').strip().casefold()
    for entry in BLADE_MODELS:
        bb = str(entry.get('baseboard') or '').strip().casefold()
        sp = str(entry.get('sku_prefix') or '').strip().casefold()
        if (bb and board_prod == bb) or (sp and sku.startswith(sp)):
            return dict(entry)
    return None


def match_hid_metadata(metadata, *, smbios=None):
    """Match a Blade HID endpoint by exact PID or SMBIOS-gated VID 1532 probe."""
    if not isinstance(metadata, dict):
        return None
    vid = metadata.get('vendor_id')
    pid = metadata.get('product_id')
    if (vid != RAZER_VID
            or metadata.get('usage_page') != BLADE_USAGE_PAGE
            or metadata.get('usage') != BLADE_USAGE
            or metadata.get('feature_report_length') != FEATURE_REPORT_LENGTH
            or type(pid) is not int
            or pid <= 0
            or pid == COOLING_PAD_PID):
        return None

    matched = _MODEL_BY_PID.get(pid)
    if matched is None:
        smbios_model = match_smbios_model(smbios)
        if not smbios_model or not smbios_model.get('allow_vid_probe'):
            return None
        matched = smbios_model

    result = dict(matched)
    result.update(
        vendor_id=vid,
        product_id=pid,
        device_id=format_device_id(vid, pid),
        display_label=format_device_label(matched, vid, pid),
    )
    return result
