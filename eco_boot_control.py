"""Single-boot Eco controller. Writes only on explicit --apply; never edits Secure Boot keys/BCD."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import sys
import uuid
from datetime import datetime,timezone
import boot_formats as fmt
from esp_identity import mounted_partition, require_windows_esp

ROOT=Path(__file__).resolve().parent
import eco_control as port
from firmware_api import Firmware

MISSING=203
INSTALL=ROOT/'installation.json'
LAST=ROOT/'last_request.json'
RECEIPT=ROOT/'trust_receipt.json'

def digest(path): return hashlib.sha256(path.read_bytes()).hexdigest()
def save(path,obj):
    tmp=path.with_name(path.name+'.tmp')
    with tmp.open('w',encoding='utf-8') as f:
        json.dump(obj,f,ensure_ascii=False,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)
def load(path): return json.loads(path.read_text(encoding='utf-8-sig'))
def read(api,name,guid=fmt.GLOBAL,optional=False):
    a=api.read(name,guid);b=api.read(name,guid)
    if a!=b: raise RuntimeError(name+': changed between reads')
    data,attrs,error=a
    if error==MISSING and optional:return None
    if error:raise RuntimeError(f'{name}: Win32 error {error}')
    return data,attrs
def write(api,name,guid,data,attrs):
    ok,error=api.write(name,guid,data,attrs)
    if not ok:raise RuntimeError(f'{name}: write rejected, Win32 error {error}')
    after=read(api,name,guid,optional=data is None)
    expected=None if data is None else (data,attrs)
    if after!=expected:
        raise RuntimeError(name+': readback mismatch')
def active_secure_boot(api):
    sb=read(api,'SecureBoot');sm=read(api,'SetupMode')
    return sb[0]==b'\x01' and sm[0]==b'\x00'
def enrollment(api):
    """Report an exact db entry; firmware remains the final dbx/signature authority."""
    image,manifest=package_image()
    proof=load(ROOT/'signature_verification.json')
    if proof['signed_efi_sha256']!=manifest['efi_sha256']:raise RuntimeError('Signature proof does not match package')
    expected=proof['authenticode_sha256'].lower()
    try:
        db=read(api,'db',fmt.SECURITY_DB)
        hashes,certs=fmt.signature_database(db[0])
        dbx=read(api,'dbx',fmt.SECURITY_DB,True)
        revoked_hashes,revoked_certs=(set(),set()) if dbx is None else fmt.signature_database(dbx[0])
        certificate=(ROOT/'EcoBoot.cer').read_bytes()
        hash_found=expected in hashes;cert_found=certificate in certs
        revoked=expected in revoked_hashes or certificate in revoked_certs
        return {'db_image_hash_found':hash_found,'db_certificate_found':cert_found,
            'exact_hash_or_certificate_revoked':revoked,'identity_listed':(hash_found or cert_found) and not revoked,
            'authenticode_sha256':expected,'firmware_execution_tested':False,
            'note':'Exact entries only; firmware performs all signature, timestamp and revocation checks.'}
    except (RuntimeError,ValueError) as exc:
        return {'identity_listed':False,'error':str(exc),'authenticode_sha256':expected}
def windows_option(api):
    order,attrs=read(api,'BootOrder')
    if not order or len(order)%2 or len(order)>512:raise RuntimeError('Unexpected BootOrder size')
    for number, in struct.iter_unpack('<H',order):
        found=read(api,f'Boot{number:04X}',optional=True)
        if found is None:continue
        try: parsed=fmt.parse_option(found[0])
        except (ValueError,UnicodeError,struct.error):continue
        if parsed['active'] and parsed['file'].lower()==fmt.WINDOWS_PATH.lower():
            if not parsed['partition_guid']:raise RuntimeError('Windows partition cannot be identified uniquely')
            return number,found[0],parsed
    raise RuntimeError('No supported Windows Boot Manager option in BootOrder')
def package_image():
    manifest=load(ROOT/'manifest.json');image=ROOT/'EFI/SO6110Eco/EcoBoot.efi'
    if digest(image)!=manifest['efi_sha256']:raise RuntimeError('Package EFI hash mismatch')
    return image,manifest
def owned_install(api):
    item=load(INSTALL);image,manifest=package_image()
    if item['efi_sha256']!=manifest['efi_sha256']:raise RuntimeError('Installed version differs; repeat supported installation/enrollment')
    actual=read(api,item['boot_variable'])
    if actual!=(bytes.fromhex(item['boot_option_hex']),7):raise RuntimeError('Eco boot entry changed; refusing to alter it')
    return item
def install(esp,apply=False):
    image,manifest=package_image()
    esp=Path(esp).resolve()
    if not esp.is_absolute() or len(esp.drive)!=2 or esp!=Path(esp.anchor):
        raise RuntimeError('ESP must be the root of an explicitly mounted drive, such as S:\\')
    info=mounted_partition(esp.drive)
    with Firmware() as api:
        number,original,parsed=windows_option(api)
        require_windows_esp(info,parsed['partition_guid'])
        current=read(api,'BootCurrent',optional=True)
        if current and len(current[0])==2:
            current_number=struct.unpack('<H',current[0])[0]
            if current_number!=number:
                actual=read(api,f'Boot{current_number:04X}',optional=True)
                if actual:
                    try: current_path=fmt.parse_option(actual[0])['file'].lower()
                    except ValueError:current_path=''
                    if current_path==fmt.WINDOWS_PATH.lower():raise RuntimeError('Current Windows entry differs from first Windows BootOrder entry; resolve this before installation')
        target=esp/'EFI/SO6110Eco/EcoBoot.efi';option=fmt.eco_option(original)
        if INSTALL.exists():
            old=owned_install(api)
            if old['boot_option_hex']!=option.hex():raise RuntimeError('Windows boot device path changed')
            variable=old['boot_variable']
        else:
            variable=None
            for n in range(0xe019,0xe119):
                name=f'Boot{n:04X}'
                if read(api,name,optional=True) is None:variable=name;break
            if variable is None:raise RuntimeError('No free boot variable in reserved search range')
        report={'operation':'install','target':str(target),'boot_variable':variable,
            'efi_sha256':manifest['efi_sha256'],'boot_option_hex':option.hex(),
            'partition_guid':parsed['partition_guid'],'windows_variable':f'Boot{number:04X}',
            'mounted_partition':info,
            'boot_order_modified':False,'secure_boot_keys_modified':False,'applied':False}
        if not apply:return report
        # Refuse replacement of an unknown existing file, regardless of its filename.
        if target.exists() and digest(target)!=manifest['efi_sha256']:raise RuntimeError('Different EFI already exists at target path; refusing replacement')
        save(ROOT/'install_intent.json',report)
        target.parent.mkdir(parents=True,exist_ok=True)
        if not target.exists():
            with target.open('xb') as f:f.write(image.read_bytes());f.flush();os.fsync(f.fileno())
        if digest(target)!=manifest['efi_sha256']:raise RuntimeError('ESP copy hash mismatch')
        if not INSTALL.exists():
            if read(api,variable,optional=True) is not None:raise RuntimeError('Boot slot became occupied')
            write(api,variable,fmt.GLOBAL,option,7)
        report['applied']=True;save(INSTALL,report)
        return report
def status():
    with Firmware() as api:
        record={'operation':'status','secure_boot_active':active_secure_boot(api),
            'battery':port.battery(),'devices':port.pnp(),'installed':INSTALL.exists()}
        setup=port.read_variable(api,port.SETUP_NAME,port.SETUP_GUID,port.SETUP_LEN)
        pbs=port.read_variable(api,port.PBS_NAME,port.PBS_GUID,port.PBS_LEN)
        import gpu_boot_mode
        record['gpu_boot_mode']=gpu_boot_mode.label(gpu_boot_mode.fields(setup,pbs))
        import gpu_modes
        try:
            from gpu_mode_board import BoardMode
            with gpu_modes.operation_lock(), BoardMode() as board:
                record['board_gpu_mode']='dedicated' if board.read() & 3 == 1 else 'standard'
        except Exception as exc:
            record['board_gpu_error']=str(exc)
        record['port_settings']={'port_control':setup[port.PORT_CONTROL],
            'device0':setup[port.DEVICE0],
            'disabled_requested':setup[port.PORT_CONTROL]==1 and setup[port.DEVICE0]==0}
        record['enrollment']=enrollment(api)
        pending=read(api,fmt.REQUEST,fmt.ECO,True)
        record['pending_request']=None if pending is None else fmt.parse_request(pending[0])
        next_boot=read(api,'BootNext',optional=True)
        record['boot_next_present']=next_boot is not None
        record['boot_next_is_ours']=False
        record['boot_result_is_current_action']=False
        result=read(api,fmt.RESULT,fmt.ECO,True)
        if result:
            if result[1]!=6:raise RuntimeError('Unexpected result variable attributes')
            record['boot_result']=fmt.parse_result(result[0])
        else:record['boot_result']=None
        if INSTALL.exists():
            item=owned_install(api);record['boot_variable']=item['boot_variable']
            record['boot_next_is_ours']=next_boot==(struct.pack('<H',int(item['boot_variable'][4:],16)),7)
            result=record['boot_result']
            if LAST.exists() and result:
                last=load(LAST);current=read(api,'BootCurrent',optional=True)
                same=current is not None and current[0]==struct.pack('<H',int(item['boot_variable'][4:],16))
                matched=last.get('mode') in (0,1) and result['nonce']==last.get('nonce') and same
                record['boot_result_is_current_action']=bool(matched and
                    (last['mode']==0 or record['port_settings']['disabled_requested']))
                if (matched and result['phase']==60
                    and result['action_success'] and result['secure_boot_active'] and result['windows_preloaded']
                    and result['request_consumed'] and result['windows_start_attempted']
                    and not result['windows_start_returned'] and same):
                    receipt=load(RECEIPT) if RECEIPT.exists() else {}
                    if receipt.get('efi_sha256')!=item['efi_sha256'] or receipt.get('nonce')!=result['nonce']:
                        save(RECEIPT,{'efi_sha256':item['efi_sha256'],'nonce':result['nonce'],
                            'recorded_utc':datetime.now(timezone.utc).isoformat(),'secure_boot_probe_passed':True,'proof_mode':last['mode']})
        record['one_shot_trust_probe_passed_historical']=RECEIPT.exists() and load(RECEIPT).get('efi_sha256')==package_image()[1]['efi_sha256']
        record['trust_probe_passed']=bool(record['one_shot_trust_probe_passed_historical'] and record['enrollment'].get('identity_listed'))
        record['trust_probe_scope']='one-shot EcoBoot.efi only; not persistent Eco or current firmware execution'
        import eco_persistent
        try:
            persistent=eco_persistent.status(api)
        except (RuntimeError,ValueError,OSError,KeyError) as exc:
            persistent={'error':str(exc),'enabled':False,'installed':False}
        record['persistent']=persistent
        if persistent.get('current_action'):
            record['boot_result']=persistent['boot_result']
            record['boot_result_is_current_action']=record['port_settings']['disabled_requested']
        import gpu_modes
        try:
            record['gpu_modes']=gpu_modes.describe(record)
            gpu_modes.confirm_boot(record['gpu_modes'])
        except Exception as exc:
            record['gpu_modes']={'current':'unknown','pending':None,'runtime_allowed':False,
                                 'can_switch':False,'title':'当前：待确认','message':str(exc),'error':str(exc)}
        return record

def enable_persistent(apply=False,internal_only=False):
    import eco_persistent
    return eco_persistent.enable(apply,internal_only)

def _preflight_gpu_mode(target, internal_only):
    import gpu_boot_mode as config
    import eco_persistent
    config._require_platform()
    with Firmware() as api:
        setup,pbs=config._read(api)
        config.validate_source(setup,pbs)
        config.require_writable(api,pbs,'dedicated' if target=='dedicated' else 'standard')
        if target=='eco':
            if not internal_only:
                raise RuntimeError('Eco 模式需要使用内屏并拔掉外接显示器。')
            import display_paths
            display=display_paths.snapshot()
            paths=display.get('paths') or []
            if (not any(p.get('internal') and p.get('available') for p in paths) or
                    any(p.get('available') and not p.get('internal') for p in paths)):
                raise RuntimeError('Eco 模式需要拔掉外接显示器并连接内屏。')
            eco_persistent.owned(api)
            if not active_secure_boot(api):
                raise RuntimeError('Secure Boot active in User Mode is required')
            eco_persistent.require_trusted(api)
            windows_option(api)


def switch_boot_mode(target, apply=False, internal_only=False):
    import gpu_modes
    import gpu_boot_mode as config
    from gpu_mode_board import BoardMode
    if target not in gpu_modes.NAMES:
        raise ValueError('Unknown boot GPU mode')
    with gpu_modes.operation_lock():
        current=status()
        state=current.get('gpu_modes') or {}
        if not state.get('can_switch'):
            raise RuntimeError(state.get('message') or '当前启动模式未确认。')
        if current.get('boot_next_present') and not current.get('boot_next_is_ours'):
            raise RuntimeError('其他程序已安排下次启动，请先完成该启动操作。')
        _preflight_gpu_mode(target,internal_only)
        report={'operation':'switch-boot-mode','target':target,'applied':False,'reboot_recommended':False}
        if not apply:
            return report
        if target==state.get('current') and not state.get('pending') and not state.get('error'):
            return report
        # Ensure the board interface is usable before canceling any Eco policy.
        with BoardMode() as board:
            board.read()
        intent=gpu_modes.new_intent(state,target)
        gpu_modes.save_state(intent)
        try:
            report['cancelled']=cancel(True)
            with Firmware() as api:
                if (read(api,'So6110EcoPersistent',fmt.ECO,True) is not None or
                        read(api,fmt.REQUEST,fmt.ECO,True) is not None or
                        read(api,'BootNext',optional=True) is not None):
                    raise RuntimeError('启动请求未完全撤销，未切换显卡配置。')
            def remember_backup(path):
                intent['backup']=path
                gpu_modes.save_state(intent)
            report['configuration']=config.request('dedicated' if target=='dedicated' else 'standard',True,
                                                  on_backup=remember_backup)
            if target=='eco':
                report['eco']=enable_persistent(True,True)
                if not report['eco'].get('applied'):
                    raise RuntimeError('Eco 启动设置未完成。')
            intent.update(phase='saved',backup=report['configuration'].get('backup_directory'))
            gpu_modes.save_state(intent)
            report.update(applied=True,reboot_recommended=True)
            return report
        except Exception as exc:
            intent.update(phase='failed',error=str(exc),recovery_needed=bool(getattr(exc,'recovery_needed',False)))
            gpu_modes.save_state(intent)
            raise

def cancel(apply=False):
    import eco_persistent
    persistent=eco_persistent.cancel(apply)
    with Firmware() as api:
        item=owned_install(api) if INSTALL.exists() else None
        next_boot=read(api,'BootNext',optional=True)
        ours=bool(item and next_boot==(struct.pack('<H',int(item['boot_variable'][4:],16)),7))
        request=read(api,fmt.REQUEST,fmt.ECO,True)
        if request:
            if request[1]!=7:raise RuntimeError('Request attributes changed; refusing deletion')
            fmt.parse_request(request[0])
        report={'operation':'cancel','remove_owned_boot_next':ours,'remove_request':request is not None,
            'port_settings_restored':False,'applied':False,'persistent':persistent}
        if not apply:return report
        save(ROOT/'cancel_intent.json',report)
        if ours:write(api,'BootNext',fmt.GLOBAL,None,7)
        if request:
            if read(api,fmt.REQUEST,fmt.ECO,True)!=request:raise RuntimeError('Request changed during cancellation')
            write(api,fmt.REQUEST,fmt.ECO,None,7)
        report['applied']=True;return report
def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('status')
    modes=sub.add_parser('mode')
    modes.add_argument('target',choices=('eco','standard','dedicated'))
    modes.add_argument('--apply',action='store_true')
    modes.add_argument('--internal-panel-only',action='store_true')
    for name in ('install','install-persistent'):
        p=sub.add_parser(name);p.add_argument('--apply',action='store_true')
        if name in ('install','install-persistent'):p.add_argument('--esp',required=True)
    a=parser.parse_args()
    try:
        if a.command=='status':r=status()
        elif a.command=='mode':r=switch_boot_mode(a.target,a.apply,a.internal_panel_only)
        elif a.command=='install':r=install(a.esp,a.apply)
        elif a.command=='install-persistent':
            import eco_persistent
            r=eco_persistent.install(a.esp,a.apply)
        print(json.dumps(r,ensure_ascii=False,indent=2));return 0
    except Exception as exc:
        print(json.dumps({'error':str(exc),'no_automatic_reboot':True},ensure_ascii=False,indent=2));return 2
if __name__=='__main__':sys.exit(main())
