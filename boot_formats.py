"""Pure wire formats; no firmware calls. CRC detects corruption, not authorization."""
import struct
import uuid
import zlib

GLOBAL='{8BE4DF61-93CA-11D2-AA0D-00E098032B8C}'
ECO='{DEAE54D6-68CE-4BED-8C88-1C4740F4EB15}'
REQUEST='So6110EcoRequest'
RESULT='So6110EcoResult'
BUILD_ID=0x20261019
WINDOWS_PATH='\\EFI\\Microsoft\\Boot\\bootmgfw.efi'
ECO_PATH='\\EFI\\SO6110Eco\\EcoBoot.efi'
SECURITY_DB='{D719B2CB-3D3A-4596-A3BC-DAD00E67656F}'
SHA256_LIST=uuid.UUID('c1c41626-504c-4092-aca9-41f936934328').bytes_le
X509_LIST=uuid.UUID('a5c059a1-94e4-4aa7-87b5-ab155c2bf072').bytes_le

def signature_database(raw):
    """Bounded EFI_SIGNATURE_LIST parser. db entries authorize identity, not a path."""
    hashes=set();certs=set();p=0
    while p<len(raw):
        if len(raw)-p<28:raise ValueError('Truncated signature-list header')
        kind=raw[p:p+16];size,header,stride=struct.unpack_from('<III',raw,p+16)
        if size<28 or size>len(raw)-p or header>size-28 or stride<16:
            raise ValueError('Invalid signature-list size')
        start=p+28+header;end=p+size
        if (end-start)%stride:raise ValueError('Signature entries do not fill their list')
        for q in range(start,end,stride):
            payload=bytes(raw[q+16:q+stride])
            if kind==SHA256_LIST:
                if stride!=48:raise ValueError('SHA256 signature entry must be 48 bytes')
                hashes.add(payload.hex())
            elif kind==X509_LIST:certs.add(payload)
        p=end
    return hashes,certs

def nodes(path):
    p=0
    while p+4<=len(path):
        kind,sub,n=struct.unpack_from('<BBH',path,p)
        if n<4 or p+n>len(path): raise ValueError('Invalid device-path node length')
        yield p,kind,sub,path[p:p+n]
        p+=n
        if kind==0x7f:
            if sub!=0xff or n!=4 or p!=len(path): raise ValueError('Only one complete device-path instance is supported')
            return
    raise ValueError('Missing End Entire device-path node')

def parse_option(raw):
    raw=bytes(raw)
    if len(raw)<12: raise ValueError('Truncated EFI_LOAD_OPTION')
    flags,path_len=struct.unpack_from('<IH',raw)
    p=6
    while p+2<=len(raw) and raw[p:p+2]!=b'\0\0': p+=2
    if p+2>len(raw): raise ValueError('Unterminated boot description')
    description=raw[6:p].decode('utf-16-le');p+=2
    if p+path_len>len(raw): raise ValueError('Device path exceeds boot option')
    path=raw[p:p+path_len];items=list(nodes(path))
    files=[node[4:].decode('utf-16-le') for _,k,s,node in items if (k,s)==(4,4)]
    if len(files)!=1 or not files[0].endswith('\0') or '\0' in files[0][:-1]:
        raise ValueError('Exactly one terminated FilePath node is required')
    partitions=[str(uuid.UUID(bytes_le=node[24:40])) for _,k,s,node in items
                if (k,s)==(4,1) and len(node)==42 and node[40:42]==b'\x02\x02']
    return {'active':bool(flags&1),'description':description,'path':path,'file':files[0][:-1],
            'optional':raw[p+path_len:],'partition_guid':partitions[0] if len(partitions)==1 else None}

def eco_option(windows_raw, image_path=ECO_PATH, description='SO6110 EcoBoot (one boot)'):
    parsed=parse_option(windows_raw)
    if not parsed['active'] or parsed['file'].lower()!=WINDOWS_PATH.lower() or not parsed['partition_guid']:
        raise ValueError('Not an active Windows boot option on a uniquely identified GPT partition')
    new=bytearray()
    for _,kind,sub,node in nodes(parsed['path']):
        if (kind,sub)==(4,4):
            text=(image_path+'\0').encode('utf-16-le');node=struct.pack('<BBH',4,4,4+len(text))+text
        new.extend(node)
    return struct.pack('<IH',1,len(new))+(description+'\0').encode('utf-16-le')+new

def make_request(mode,nonce):
    if mode not in (0,1) or len(nonce)!=16 or nonce==bytes(16): raise ValueError('Invalid request identity')
    data=struct.pack('<8sIIII16sI',b'SO6ECO01',1,48,mode,3 if mode else 0,nonce,0)
    return data+struct.pack('<I',zlib.crc32(data))

def parse_request(raw):
    if len(raw)!=48 or zlib.crc32(raw[:44])!=struct.unpack_from('<I',raw,44)[0]: raise ValueError('Request length/CRC mismatch')
    magic,ver,size,mode,flags,nonce,reserved=struct.unpack('<8sIIII16sI',raw[:44])
    if magic!=b'SO6ECO01' or ver!=1 or size!=48 or reserved or nonce==bytes(16) or (mode,flags) not in ((0,0),(1,3)):
        raise ValueError('Invalid request fields')
    return {'mode':mode,'nonce':nonce.hex()}

def parse_result(raw, build_id=BUILD_ID):
    if len(raw)!=64 or zlib.crc32(raw[:60])!=struct.unpack_from('<I',raw,60)[0]: raise ValueError('Result length/CRC mismatch')
    magic,version,size,nonce,phase,flags,g40,g9,status,build,crc=struct.unpack('<8sII16sIIIIQII',raw)
    if magic!=b'S6RES001' or version!=1 or size!=64 or build!=build_id: raise ValueError('Result version/build mismatch')
    return {'nonce':nonce.hex(),'phase':phase,'flags':flags,'secure_boot_active':bool(flags&1),
        'windows_preloaded':bool(flags&2),'request_consumed':bool(flags&4),
        'poweroff_procedure_entered':bool(flags&8),'control_bits_confirmed':bool(flags&16),
        'persistent_policy_revalidated':bool(flags&256),
        'windows_start_attempted':bool(flags&64),'windows_start_returned':bool(flags&128),
        'gpio40_byte':None if g40==0xffffffff else f'0x{g40:02x}',
        'gpio9_byte':None if g9==0xffffffff else f'0x{g9:02x}',
        'status':f'0x{status:016x}','action_success':status==0,'physical_rail':'NOT_MEASURED'}
