"""Persistent Eco policy and owned BootOrder entry. No reboot or live GPIO calls.

Separate signed image, variables and receipt preserve the proven one-shot route.
The firmware rechecks Setup, the inactive link and policy on EVERY firmware boot.
"""
import argparse
import json
import os
from pathlib import Path
import struct
import uuid

import boot_formats as f
import eco_boot_control as c

REQUEST = 'So6110EcoPersistent'
RESULT = 'So6110EcoPersistentResult'
BUILD = 0x20261022
EFI_PATH = r'\EFI\SO6110Eco\EcoBootPersistent.efi'


def file(name):
    return c.ROOT / name


def package():
    folder = file('persistent')
    meta = c.load(folder / 'manifest.json')
    image = folder / 'EcoBootPersistent.efi'
    proof = c.load(folder / 'signature_verification.json')
    if c.digest(image) != meta['efi_sha256'] or proof['signed_efi_sha256'] != meta['efi_sha256']:
        raise RuntimeError('Persistent EFI package hash mismatch')
    if proof['signature_math'] != 'PASS' or proof['pe_digest'] != 'PASS':
        raise RuntimeError('Persistent EFI signature verification is incomplete')
    return image, meta, proof


def owned(api, verify_package=True):
    item = c.load(file('persistent_installation.json'))
    if verify_package:
        _, meta, _ = package()
        if item['efi_sha256'] != meta['efi_sha256']:
            raise RuntimeError('Persistent EFI changed; install and enroll the new file first')
    if c.read(api, item['boot_variable']) != (bytes.fromhex(item['boot_option_hex']), 7):
        raise RuntimeError('Persistent boot entry was changed outside SO6110')
    return item


def enrollment(api):
    """Current persistent image identity only; historical probes are not db proof."""
    _, meta, proof = package()
    cert = (file('persistent') / 'EcoBoot.cer').read_bytes()
    digest = proof['authenticode_sha256'].lower()
    state = {'efi_path': EFI_PATH, 'efi_sha256': meta['efi_sha256'],
             'authenticode_sha256': digest, 'identity_listed': False,
             'firmware_execution_tested': False,
             'note': 'Exact db/dbx entries only; firmware performs final signature and revocation checks.'}
    try:
        hashes, certs = f.signature_database(c.read(api, 'db', f.SECURITY_DB)[0])
        dbx = c.read(api, 'dbx', f.SECURITY_DB, True)
        revoked_h, revoked_c = f.signature_database(dbx[0]) if dbx else (set(), set())
        revoked = digest in revoked_h or cert in revoked_c
        listed = (digest in hashes or cert in certs) and not revoked
        state.update(db_image_hash_found=digest in hashes, db_certificate_found=cert in certs,
                     exact_hash_or_certificate_revoked=revoked, identity_listed=listed,
                     reason='revoked' if revoked else 'listed' if listed else 'missing')
    except (RuntimeError, ValueError, OSError) as exc:
        state.update(reason='error', error=str(exc))
    return state


def trusted(api):
    state = enrollment(api)
    if state.get('error'):
        raise RuntimeError('Eco db read failed: ' + state['error'])
    return state['identity_listed']


def require_trusted(api):
    state = enrollment(api)
    if state['reason'] == 'error':
        raise RuntimeError('Eco db read failed: ' + state['error'])
    if state['reason'] == 'revoked':
        raise RuntimeError('Register the NEW: Eco dbx revoked; 当前 Eco 文件或证书在吊销库中，不能启用。')
    if not state['identity_listed']:
        raise RuntimeError('Register the NEW: Eco db missing; 请在 BIOS 的 db 追加登记当前 EcoBootPersistent.efi。')
    return state


def order(api):
    raw, attrs = c.read(api, 'BootOrder')
    if attrs != 7 or not raw or len(raw) % 2 or len(raw) > 512:
        raise RuntimeError('Unexpected BootOrder format')
    values = [n for n, in struct.iter_unpack('<H', raw)]
    if len(set(values)) != len(values):
        raise RuntimeError('Duplicate BootOrder entries; resolve before changing order')
    return raw, values


def replace_image(target, data):
    """Write a complete sibling first; never truncate the active boot image."""
    stage = target.with_name(target.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with stage.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if stage.read_bytes() != data:
            raise RuntimeError('Persistent EFI staged copy mismatch')
        os.replace(stage, target)
    finally:
        if stage.exists():
            stage.unlink()


def install(esp, apply=False):
    image, meta, _ = package()
    esp = Path(esp).resolve()
    if len(esp.drive) != 2 or esp != Path(esp.anchor):
        raise RuntimeError('ESP must be an explicitly mounted drive root')
    info = c.mounted_partition(esp.drive)
    with c.Firmware() as api:
        _, windows, parsed = c.windows_option(api)
        c.require_windows_esp(info, parsed['partition_guid'])
        option = f.eco_option(windows, EFI_PATH, 'SO6110 Eco (persistent)')
        item = None
        if file('persistent_installation.json').exists():
            item = owned(api, False)
            if item['boot_option_hex'] != option.hex():
                raise RuntimeError('Windows boot device path changed')
            variable = item['boot_variable']
        else:
            variable = next((f'Boot{n:04X}' for n in range(0xe119, 0xe219)
                             if c.read(api, f'Boot{n:04X}', optional=True) is None), None)
            if variable is None:
                raise RuntimeError('No free persistent boot entry')
        target = esp / 'EFI/SO6110Eco/EcoBootPersistent.efi'
        upgrading = bool(item and item['efi_sha256'] != meta['efi_sha256'])
        report = {'operation': 'install-persistent', 'target': str(target), 'boot_variable': variable,
                  'boot_option_hex': option.hex(), 'efi_sha256': meta['efi_sha256'],
                  'partition_guid': parsed['partition_guid'], 'boot_order_modified': False,
                  'upgrading': upgrading, 'applied': False}
        if not apply:
            return report
        # An armed existing image must never be replaced before the new image's
        # identity is enrolled. BootOrder and the persistent policy stay intact.
        if upgrading and (not c.active_secure_boot(api) or not trusted(api)):
            raise RuntimeError('Enroll the update before replacement; the installed EFI is unchanged')
        previous = target.read_bytes() if target.exists() else None
        previous_hash = c.digest(target) if previous is not None else None
        allowed = {meta['efi_sha256']}
        if item:
            allowed.add(item['efi_sha256'])
        if previous_hash is not None and previous_hash not in allowed:
            raise RuntimeError('Different persistent EFI at target; refusing replacement')
        if upgrading and previous_hash == item['efi_sha256']:
            history = file('persistent') / 'history' / previous_hash
            history.mkdir(parents=True, exist_ok=True)
            backup = history / 'esp_before.efi'
            if backup.exists() and backup.read_bytes() != previous:
                raise RuntimeError('Persistent EFI backup conflict')
            if not backup.exists():
                with backup.open('xb') as stream:
                    stream.write(previous)
                    stream.flush()
                    os.fsync(stream.fileno())
            receipt = history / 'installation_before.json'
            if not receipt.exists():
                c.save(receipt, item)
            report.update(previous_efi_sha256=previous_hash, backup=str(backup))
        c.save(file('persistent_install_intent.json'), report)
        target.parent.mkdir(parents=True, exist_ok=True)
        if item:
            owned(api, False)
        changed = previous_hash != meta['efi_sha256']
        try:
            if changed:
                replace_image(target, image.read_bytes())
            if c.digest(target) != meta['efi_sha256']:
                raise RuntimeError('Persistent ESP copy hash mismatch')
            existing = c.read(api, variable, optional=True)
            if existing is None:
                c.write(api, variable, f.GLOBAL, option, 7)
            elif existing != (option, 7):
                raise RuntimeError('Persistent boot slot became occupied')
            report['applied'] = True
            c.save(file('persistent_installation.json'), report)
        except Exception:
            # Restore the known previous image if commit/reporting fails. Do not
            # overwrite a file that another writer replaced during this action.
            if changed and previous is not None and target.exists() and c.digest(target) == meta['efi_sha256']:
                replace_image(target, previous)
            raise
        return report


def status(api):
    policy = c.read(api, REQUEST, f.ECO, True)
    parsed = None
    if policy:
        if policy[1] != 7:
            raise RuntimeError('Persistent policy attributes changed')
        parsed = f.parse_request(policy[0])
    state = {'installed': file('persistent_installation.json').exists(), 'enabled': False,
             'policy': parsed, 'first_in_order': False, 'current_action': False, 'boot_result': None}
    if not state['installed']:
        return state
    item = owned(api, False)
    _, meta, _ = package()
    state['update_available'] = item['efi_sha256'] != meta['efi_sha256']
    state['installed_efi_sha256'] = item['efi_sha256']
    state['package_efi_sha256'] = meta['efi_sha256']
    _, values = order(api)
    number = int(item['boot_variable'][4:], 16)
    state.update(boot_variable=item['boot_variable'], first_in_order=values[0] == number)
    state['enabled'] = bool(parsed and parsed['mode'] == 1 and state['first_in_order'])
    state['enrollment'] = enrollment(api)
    state['package_trusted_identity_listed'] = state['enrollment']['identity_listed']
    state['trusted_identity_listed'] = (None if state['update_available']
                                        else state['package_trusted_identity_listed'])
    result = c.read(api, RESULT, f.ECO, True)
    if result:
        if result[1] != 6:
            raise RuntimeError('Persistent result must be volatile BS/RT')
        state['boot_result'] = f.parse_result(result[0], BUILD)
        current = c.read(api, 'BootCurrent', optional=True)
        state['current_action'] = bool(parsed and current and current[0] == struct.pack('<H', number)
                                      and state['boot_result']['nonce'] == parsed['nonce'])
    return state


def enable(apply=False, internal_only=False):
    """Pair the new animation with an exact Windows UI backup/restore lifecycle."""
    _, meta, _ = package()
    if meta.get('windows_boot_ui') != 'eco-only-restore-on-exit':
        return _enable(apply, internal_only)
    checked = _enable(False, internal_only)
    import boot_visuals
    if not apply:
        checked['windows_boot_visuals'] = boot_visuals.preview(c.ROOT)
        return checked
    token = boot_visuals.begin(c.ROOT)
    try:
        report = _enable(True, internal_only)
        report['windows_boot_visuals'] = {'hidden': True, 'restore_on_exit': True}
        return report
    except Exception as failure:
        try:
            boot_visuals.restore(c.ROOT, token=token)
        except Exception as cleanup:
            raise RuntimeError('Eco 启用失败，Windows 启动显示恢复未完成；请切回标准模式重试恢复。'
                               + str(cleanup)) from failure
        raise


def _enable(apply=False, internal_only=False):
    if not internal_only:
        raise RuntimeError('Confirm internal panel only and disconnect external displays')
    with c.Firmware() as api:
        item = owned(api)
        if not c.active_secure_boot(api):
            raise RuntimeError('Secure Boot active in User Mode is required')
        require_trusted(api)
        if c.read(api, 'BootNext', optional=True) is not None or c.read(api, f.REQUEST, f.ECO, True):
            raise RuntimeError('Another boot request is pending; cancel it before enabling persistent Eco')
        c.windows_option(api)  # Preserve an actual Windows fallback, not just an entry number.
        before, numbers = order(api)
        old_policy = c.read(api, REQUEST, f.ECO, True)
        if old_policy:
            if old_policy[1] != 7:
                raise RuntimeError('Persistent policy attributes changed')
            f.parse_request(old_policy[0])
        setup = c.port.read_variable(api, c.port.SETUP_NAME, c.port.SETUP_GUID, c.port.SETUP_LEN)
        pbs = c.port.read_variable(api, c.port.PBS_NAME, c.port.PBS_GUID, c.port.PBS_LEN)
        c.port.validate(setup, pbs)
    number = int(item['boot_variable'][4:], 16)
    target = struct.pack('<H', number) + b''.join(struct.pack('<H', x) for x in numbers if x != number)
    if len(target) > 512:
        raise RuntimeError('BootOrder would exceed the supported 512-byte limit')
    nonce = uuid.uuid4().bytes
    policy = f.make_request(1, nonce)
    report = {'operation': 'enable-persistent', 'nonce': nonce.hex(), 'before_order_hex': before.hex(),
              'target_order_hex': target.hex(), 'old_policy_hex': old_policy[0].hex() if old_policy else None,
              'efi_sha256': item['efi_sha256'], 'applied': False, 'reboot_recommended': True}
    if not apply:
        return report
    c.save(file('persistent_intent.json'), report)
    report['port_change'] = c.port.command_disable(argparse.Namespace(apply=True, no_reboot=True))
    if report['port_change'].get('result') not in ('SETTINGS_READBACK_PASS', 'ALREADY_DISABLED_REQUESTED'):
        raise RuntimeError('Device0 is not confirmed disabled; persistent Eco was not armed')
    with c.Firmware() as api:
        owned(api)
        if order(api)[0] != before or c.read(api, REQUEST, f.ECO, True) != old_policy:
            raise RuntimeError('Boot state changed; Device0 may already be Disabled, no persistent policy written')
        if c.read(api, 'BootNext', optional=True) is not None:
            raise RuntimeError('A BootNext appeared; persistent Eco not armed')
        try:
            c.write(api, REQUEST, f.ECO, policy, 7)
            if target != before:
                c.write(api, 'BootOrder', f.GLOBAL, target, 7)
            if c.read(api, REQUEST, f.ECO) != (policy, 7) or order(api)[0] != target:
                raise RuntimeError('Persistent request/order did not survive readback')
            report['applied'] = True
            c.save(file('persistent_state.json'), report)
        except Exception as exc:
            # Attempt both owned rollback steps even if one is refused. A failed
            # policy deletion must not prevent restoring our matching priority.
            rollback_errors = []
            try:
                if c.read(api, REQUEST, f.ECO, True) == (policy, 7):
                    c.write(api, REQUEST, f.ECO, old_policy[0] if old_policy else None, 7)
            except Exception as cleanup:
                rollback_errors.append('policy: ' + str(cleanup))
            try:
                if target != before and order(api)[0] == target:
                    c.write(api, 'BootOrder', f.GLOBAL, before, 7)
            except Exception as cleanup:
                rollback_errors.append('BootOrder: ' + str(cleanup))
            if rollback_errors:
                failure = report | {'applied': False, 'error': str(exc),
                                    'rollback_errors': rollback_errors,
                                    'port_may_be_disabled': True}
                try:
                    c.save(file('persistent_failure.json'), failure)
                except OSError as cleanup:
                    rollback_errors.append('failure log: ' + str(cleanup))
                raise RuntimeError('Persistent Eco rollback incomplete; settings may remain saved. '
                                   'Use Restore before restarting. ' + '; '.join(rollback_errors)) from exc
            raise
    return report


def cancel(apply=False):
    # Clear Eco policy/priority before restoring the previous Windows UI value.
    report = _cancel(apply)
    if apply:
        import boot_visuals
        report['windows_boot_visuals'] = boot_visuals.restore(c.ROOT)
    return report


def _cancel(apply=False):
    with c.Firmware() as api:
        policy = c.read(api, REQUEST, f.ECO, True)
        if policy is None and not file('persistent_installation.json').exists():
            return {'operation': 'cancel-persistent', 'remove_policy': False,
                    'remove_boot_priority': False, 'applied': False}
        if policy:
            if policy[1] != 7:
                raise RuntimeError('Persistent policy attributes changed; cannot safely cancel')
            f.parse_request(policy[0])
        # Cancellation does not require the local package/certificate to remain
        # available; ownership is proved by the saved boot option bytes.
        item = owned(api, False) if file('persistent_installation.json').exists() else None
        before, numbers = order(api)
        number = int(item['boot_variable'][4:], 16) if item else None
        target = b''.join(struct.pack('<H', x) for x in numbers if x != number)
        if not target:
            raise RuntimeError('No fallback boot entry remains; restore Windows Boot Manager first')
        next_boot = c.read(api, 'BootNext', optional=True)
        our_next = item and next_boot == (struct.pack('<H', number), 7)
        report = {'operation': 'cancel-persistent', 'remove_policy': policy is not None,
                  'remove_boot_priority': target != before, 'applied': False}
        if not apply:
            return report
        c.save(file('persistent_cancel_intent.json'), report | {'before_order_hex': before.hex()})
        if policy:
            if c.read(api, REQUEST, f.ECO, True) != policy:
                raise RuntimeError('Persistent policy changed during cancellation')
            c.write(api, REQUEST, f.ECO, None, 7)
        if target != before:
            if order(api)[0] != before:
                raise RuntimeError('BootOrder changed; policy cleared, refresh to remove priority')
            c.write(api, 'BootOrder', f.GLOBAL, target, 7)
        if our_next:
            if c.read(api, 'BootNext', optional=True) != next_boot:
                raise RuntimeError('BootNext changed; policy cleared, external BootNext preserved')
            c.write(api, 'BootNext', f.GLOBAL, None, 7)
        report['applied'] = True
        c.save(file('persistent_state.json'), report)
        return report
