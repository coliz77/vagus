"""Critical platform components excluded from all background cleanup actions."""
import ntpath


PROTECTED_SERVICE_NAMES = frozenset({'nvpcf', 'fvsvc'})
PROTECTED_DEVICE_IDS = frozenset({r'acpi\nvda0820\npcf'})
PROTECTED_DISPLAY_NAMES = frozenset({
    'nvidia platform controllers and framework', 'nvidia framework',
    'nvidia frameview', 'nvidia frameview sdk', 'nvidia frameview sdk service',
})
PROTECTED_BINARY_NAMES = frozenset({
    'nvpcf.exe', 'nvpcf.sys', 'fvsvc.exe',
    'nvfvsdksvc.exe', 'nvfvsdksvc_x64.exe', 'nvfvsdksvc_x86.exe',
})


def is_protected(*identities):
    """Accept service, device, display or executable identity, case-insensitively.

    Preserve both the platform Framework driver and FrameView SDK service.
    Check both scanned identities and freshly resolved identities before acting.
    """
    for identity in identities:
        if not isinstance(identity, str):
            continue
        value = identity.strip().strip('"').replace('/', '\\').casefold()
        if (value in PROTECTED_SERVICE_NAMES or value in PROTECTED_DEVICE_IDS
                or value in PROTECTED_DISPLAY_NAMES
                or ntpath.basename(value) in PROTECTED_BINARY_NAMES
                or value == r'acpi\nvda0820'
                or value.startswith('acpi\\nvda0820\\')):
            return True
    return False
