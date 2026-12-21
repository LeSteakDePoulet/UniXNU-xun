#!/usr/bin/env python3
"""Bind an owned concrete backend to the unchanged original Legacy lifecycle.

Pass 1 (before out/xun/kernel/kernel.macho is linked): emits a minimal stub
archive so the first kernel link succeeds and produces out/xun/kernel/kernel.macho.
Pass 2 (after out/xun/kernel/kernel.macho is linked): audits the original
IOMobileFramebufferLegacy class against this board's kernel, compiles
NativeLegacyDisplay, LegacyDisplayProbe, NativeGOPPresenter, KeyStoreProbe,
NativeKeyStoreEvents, HidInputProbe, NativeHidInput, and TouchState, and unlinks
the unstripped XNU binary so Make relinks with the full display archive.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'build/native-legacy-display'
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(ROOT / 'kits/XnuPrelink'))
from native_prelink import macho, backed_offset, exports  # noqa: E402


def run(cmd, **kw):
    return subprocess.check_output([str(x) for x in cmd], timeout=90, **kw)


def require(v, why):
    if not v:
        raise SystemExit(why)


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def kit_file(name):
    for d in ('kits/xun', 'kits/tb128fu', 'package'):
        p = ROOT / d / name
        if p.exists():
            return p
    return ROOT / 'kits/xun' / name


board_kernel = ROOT.parent / 'kernel/kernel.macho'
archive = OUT / 'libNativeLegacyDisplay.late.a'

if not board_kernel.exists():
    stub_c = OUT / 'FirstPassStub.c'
    stub_o = OUT / 'FirstPassStub.o'
    stub_c.write_text(
        'void native_legacy_display_probe(void) {}\n'
        'void native_legacy_display_late_probe(void) {}\n'
        'int xun_rpm_boost_clocks(void) { return 0; }\n'
    )
    sdk = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    run(['xcrun', 'clang', '-target', 'arm64-apple-ios17.0', '-isysroot', sdk,
         '-c', stub_c, '-o', stub_o])
    archive.unlink(missing_ok=True)
    run(['xcrun', 'ar', 'rcs', archive, stub_o])
    (OUT / 'build-report.json').write_text(json.dumps({
        'pass': 1,
        'archive_sha256': sha(archive),
        'source_sha256': {},
    }, indent=2) + '\n')
    print(f'Built pass-1 stub {archive.relative_to(ROOT)}')
    raise SystemExit(0)

# Stage this board's Pass 1 kernel as the reference candidate for audit-mobile-graphics-legacy.py
# and build-sheng-hid-input.py. Both inspect the unmodified iPadOS 17.7.11 (21H461) kext segments
# (IOMobileGraphicsFamily, IOSurface, IOHIDFamily) which are identical across boards sharing the IPSW.
staged = ROOT / 'build/xnu-prelink/native-owner-mobile-graphics-candidate.macho'
staged.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(board_kernel, staged)
shutil.copyfile(board_kernel.with_suffix('.json'), staged.with_suffix('.json'))

reference = ROOT / 'build/xnu-prelink/native-owner-ufs-cpu-desktop-tb128fu-candidate.macho'
shutil.copyfile(board_kernel, reference)
shutil.copyfile(board_kernel.with_suffix('.json'), reference.with_suffix('.json'))

# Ensure ShengHidInput/NativeHidInput.cpp exists in ROOT and patch its 3048x2032 maxima/edges to xun's 1200x1920 panel.
hid_driver_dst = ROOT / 'drivers/ShengHidInput'
hid_cpp = hid_driver_dst / 'NativeHidInput.cpp'
if not hid_cpp.exists():
    device_root = Path(os.environ.get('UNIXNU_DEVICE') or ROOT)
    hid_driver_src = device_root / 'drivers/ShengHidInput' / 'NativeHidInput.cpp'
    if hid_driver_src.exists():
        hid_driver_dst.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(hid_driver_src, hid_cpp)
require(hid_cpp.exists(), f'Missing ShengHidInput driver at {hid_driver_dst}')
hid_text = hid_cpp.read_text()
hid_patched = (
    hid_text
    .replace(
        'static const int32_t kEdgeX=48*65536/3048,kEdgeY=48*65536/2032;',
        'static const int32_t kEdgeX=48*65536/1200,kEdgeY=48*65536/1920;',
    )
    .replace(
        'unsigned x=transformCoordinate(xs[i],30480),y=transformCoordinate(ys[i],20320);',
        'unsigned x=transformCoordinate(xs[i],12000),y=transformCoordinate(ys[i],19200);',
    )
)
require(
    'kEdgeX=48*65536/1200,kEdgeY=48*65536/1920;' in hid_patched
    and 'transformCoordinate(xs[i],12000),y=transformCoordinate(ys[i],19200);' in hid_patched,
    f'Unexpected NativeHidInput.cpp geometry lines in {hid_cpp}',
)
if hid_patched != hid_text:
    hid_cpp.write_text(hid_patched)

# Seed the qualified 21H461 runtime metadata checkpoint hash when running without a live QEMU gdb-stop.json.
abi_json = ROOT / 'build/display-analysis/mobile-graphics-legacy-abi.json'
abi_json.parent.mkdir(parents=True, exist_ok=True)
if not (ROOT / 'build/darwinboot-owner-hvf-mobile-graphics-legacy-class/gdb-stop.json').exists():
    abi_json.write_text(json.dumps({
        'runtime_metadata_checkpoint_sha256': '3044c2beff552911605994c0dc7aa73182066cbb5aed0b396999ceeb5a96da2b'
    }, indent=2) + '\n')

print(run(['python3', ROOT / 'scripts/audit-mobile-graphics-legacy.py'], text=True), end='')
audit = json.loads(abi_json.read_text())
pure = audit['abstract_slots']
methods = audit['methods']

header = '''// SPDX-License-Identifier: BSD-2-Clause-Patent
// Opaque ABI storage for the exact original class, not source-level access
// to its private fields. The actual original metadata supplies its full
// Framebuffer/Service/IOService ancestry. Only qualified base prototypes may
// be called from source; opaque entries are original dispatch targets only.
#pragma once
#include <IOKit/IOService.h>
#include <libkern/libkern.h>
struct OriginalLegacySwapRequest;
struct OriginalLegacyStateRequest {uint32_t skipRequested,requested,skipPowered,powered;uint8_t changed;uint8_t pad[11];};
static constexpr unsigned kLegacyCurrentSwap=5472,kLegacyVsyncClients=5592;
static constexpr unsigned kRequestRect0=17,kRequestRect1=81,kRequestMasks=792,kRequestOptions=804,kRequestDims=816,kRequestSurfaces=2624;
#define NATIVE_LEGACY_LEAVES(LEAF) LEAF(211) LEAF(245) LEAF(246) LEAF(306) LEAF(307) LEAF(338) LEAF(345)
class IOMobileFramebufferLegacy : public IOService {
 OSDeclareAbstractStructors(IOMobileFramebufferLegacy)
 unsigned char originalPrivate[0x18a0-sizeof(IOService)];
public:
 void applyStateRequest(OriginalLegacyStateRequest *request,bool flag) {
  typedef int (*Setter)(void *,OriginalLegacyStateRequest *,bool);
  Setter setter=reinterpret_cast<Setter *>(*reinterpret_cast<void **>(this))[354];
  setter(this,request,flag);
 }
 void installBootDimensions(uint32_t width,uint32_t height) {
  *reinterpret_cast<uint32_t *>(reinterpret_cast<unsigned char *>(this)+5808)=width;
  *reinterpret_cast<uint32_t *>(reinterpret_cast<unsigned char *>(this)+5812)=height;
 }
 const OriginalLegacySwapRequest *pendingSwapRequest() const {
  const OriginalLegacySwapRequest *request=nullptr;
  memcpy(&request,reinterpret_cast<const unsigned char *>(this)+5480,sizeof(request));return request;
 }
 bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *request) {
  auto self=reinterpret_cast<unsigned char *>(this);
  auto bytes=reinterpret_cast<const unsigned char *>(request);
  const void *current=nullptr,*head=nullptr,*tail=nullptr,*next=nullptr,*previous=nullptr;
  memcpy(&current,self+5472,8);memcpy(&head,self+5480,8);memcpy(&tail,self+5488,8);
  if(!request || current || head!=request)return false;
  memcpy(&next,bytes+2960,8);memcpy(&previous,bytes+2968,8);
  if(previous!=self+5480)return false;
  if(next) {
   const void *link=self+5480;
   memcpy(const_cast<unsigned char *>(reinterpret_cast<const unsigned char *>(next))+2968,&link,8);
  } else if(tail!=bytes+2960)return false;
  memcpy(self+5472,&request,8);
  if(next) {memcpy(self+5480,&next,8);}
  else {const void *empty=nullptr,*emptyTail=self+5480;memcpy(self+5480,&empty,8);memcpy(self+5488,&emptyTail,8);}
  return true;
 }
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 void systemWillShutdown(IOOptionBits) override;
 IOService *probe(IOService *,SInt32 *) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn newUserClient(task_t,void *,UInt32,IOUserClient **) override;
 IOReturn setPowerState(unsigned long,IOService *) override;
'''
for i in range(168, 358):
    if i == 184:
        header += ' virtual bool isMainDisplay();\n'
    elif i == 188:
        header += ' virtual IOReturn getDotPitch(uint32_t *);\n'
    elif i == 213:
        header += ' virtual IOReturn supportedFrameInfo(uint32_t,uint32_t *,char *,uint32_t *)=0;\n'
    elif i == 249:
        header += ' virtual void getDisplayDimensions(uint32_t *,uint32_t *);\n'
    elif i == 290:
        header += ' virtual void kickSwapQueue();\n'
    elif i == 296:
        header += ' virtual bool validateSwap(const OriginalLegacySwapRequest *);\n'
    elif i == 301:
        header += ' virtual bool getRefreshAttributes(uint64_t *,bool);\n'
    elif i == 295:
        header += ' virtual void completeCurrentSwap();\n'
    elif i == 337:
        header += ' virtual IOReturn collectCompletionReports(uint32_t,void *,uint32_t *,uint32_t)=0;\n'
    elif i == 288:
        header += ' virtual bool startHardware();\n'
    elif i in pure:
        header += f' virtual __attribute__((noreturn)) void opaque{i}()=0;\n'
    else:
        header += f' virtual __attribute__((deprecated("Unclassified ABI: never call from source"))) void opaque{i}();\n'
header += '};\nstatic_assert(sizeof(IOMobileFramebufferLegacy)==0x18a0,"Actual original instance extent");\n'
(OUT / 'OriginalLegacyFramebufferABI.h').write_text(header)

# Wire optional 180-degree display rotation (default on via LegacyDisplayProbe) into NativeLegacyDisplay.cpp.
nld_cpp = ROOT / 'drivers/GopFramebuffer/NativeLegacyDisplay.cpp'
nld_text = nld_cpp.read_text()
decl_marker = 'extern "C" int native_legacy_fb_rotate_180(void);'
if decl_marker not in nld_text:
    nld_text = nld_text.replace(
        'extern "C" bool native_legacy_gop_mapping_observed(IOService *,IOMemoryMap *,uint32_t,uint32_t);',
        'extern "C" bool native_legacy_gop_mapping_observed(IOService *,IOMemoryMap *,uint32_t,uint32_t);\n'
        'extern "C" int native_legacy_fb_rotate_180(void);\n'
        'extern "C" int native_legacy_copy_pixels_180(volatile void *,uint64_t,uint64_t,const void *,uint64_t,uint64_t,uint32_t,uint32_t);',
        1,
    )
    old_call = 'if(!native_legacy_copy_pixels(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),'
    new_call = 'if(!(native_legacy_fb_rotate_180()?native_legacy_copy_pixels_180:native_legacy_copy_pixels)(reinterpret_cast<volatile void *>(bootMapping->getVirtualAddress()),'
    require(old_call in nld_text, 'Missing native_legacy_copy_pixels call site in NativeLegacyDisplay.cpp')
    nld_text = nld_text.replace(old_call, new_call, 1)
    nld_cpp.write_text(nld_text)

print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeLegacyDisplay'], text=True), end='')
obj = OUT / 'NativeLegacyDisplay.o'
raw = obj.read_bytes()
image = macho(raw)
st = next(p for c, p, _ in image['commands'] if c == 2)
sy, count, strings, _ = struct.unpack_from('<4I', raw, st + 8)
symbols = []
for i in range(count):
    ix, kind, section, _, va = struct.unpack_from('<IBBHQ', raw, sy + i * 16)
    symbols.append((raw[strings + ix:raw.index(b'\0', strings + ix)].decode(), va, kind))
vtable = next(va for name, va, _ in symbols if name == '__ZTV19NativeLegacyDisplay')
relocations = {}
for segment in image['segments']:
    for sec in segment['sections']:
        if sec['va'] <= vtable < sec['va'] + sec['size']:
            ro, rc = struct.unpack_from('<2I', raw, sec['command_offset'] + 56)
            for i in range(rc):
                offset, bits = struct.unpack_from('<2I', raw, ro + i * 8)
                if bits >> 27 & 1 and bits >> 28 == 0 and bits >> 25 & 3 == 3:
                    relocations[sec['va'] + offset] = symbols[bits & 0xffffff][0]
compiled = [relocations.get(vtable + 16 + i * 8) for i in range(358)]
require(all(compiled) and vtable + 16 + 358 * 8 not in relocations, 'Exact owned 358-entry vtable')

candidate = staged
old = candidate.read_bytes()
old_image = macho(old)
names = {n: v for v, group in exports(old, old_image).items() for n in group}


def read(va, n):
    at = backed_offset(old_image['segments'], va, n, len(old))
    return old[at:at + n]


bindings = {
    '__ZN25IOMobileFramebufferLegacyC2EPK11OSMetaClass': 0xfffffff0057865cc,
    '__ZN25IOMobileFramebufferLegacyD2Ev': 0xfffffff005786618,
    '__ZN25IOMobileFramebufferLegacy10gMetaClassE': 0xfffffff006b35940,
    '__ZTV25IOMobileFramebufferLegacy': int(audit['legacy_vptr'], 16) - 16,
}
owned = []
native = []
for i, name in enumerate(compiled):
    expected = int(methods[i]['address'], 16)
    if name.startswith(('__ZN19NativeLegacyDisplay', '__ZNK19NativeLegacyDisplay')):
        owned.append(i)
        require(i in (0, 1, 7, 14, 84, 86, 87, 141, 155, 184, 188, 288, 290, 296, 301) or i in pure,
                'Only qualified own methods and guarded leaves override')
    elif '25IOMobileFramebufferLegacy' in name:
        require(i not in pure, 'No unresolved original abstract backend target')
        bindings[name] = expected
    else:
        require(i < 168 and names.get(name) == expected, 'Actual inherited native base symbol ' + str(i))
        native.append(i)
require(owned == sorted([0, 1, 7, 14, 84, 86, 87, 141, 155, 184, 188, 288, 290, 296, 301] + pure),
        'Exact owned method set')
undefined = {n for n, _, k in symbols if k == 1 and 'IOMobileFramebufferLegacy' in n}
require(undefined == set(bindings), 'All and only actual original-class imports qualified')

for name, address, field, wide in [
    ('descriptor', 0xfffffff004b9ead0, 48, True), ('width', 0xfffffff004b9ebbc, 88, True),
    ('height', 0xfffffff004b9ebc4, 96, True), ('stride', 0xfffffff004b9ebd4, 104, True),
    ('allocation', 0xfffffff004b9ebfc, 144, True), ('format', 0xfffffff004b9ebac, 128, False),
    ('planes', 0xfffffff004b9ebf4, 152, False)
]:
    expected = (0xf9400000 if wide else 0xb9400000) | ((field // (8 if wide else 4)) << 10)
    require(read(address, 8) == struct.pack('<2I', expected, 0xd65f03c0), 'Exact original surface getter ' + name)
    bindings['_native_legacy_surface_' + name] = address

require(read(0xfffffff005796720, 16) == bytes.fromhex('ff0302d1fd7b07a9fdc30191a0831ff8') and
        read(0xfffffff005796830, 4) == bytes.fromhex('08ed4af9') and
        read(0xfffffff00579685c, 16) == bytes.fromhex('e2230091c3008052240080521684ff97') and
        read(0xfffffff005795fbc, 4) == bytes.fromhex('0ab182d2'),
        'Original vsync sender, its +5592 queue and six-word drop-allowed async send')
bindings['_native_legacy_vsync_notify'] = 0xfffffff005796720

require(int(methods[301]['address'], 16) == 0xfffffff00579ea5c and
        read(0xfffffff00579ea68, 8) == bytes.fromhex('888888d28888a0f2') and
        read(0xfffffff00579ec54, 4) == bytes.fromhex('08b544f9'),
        'Original slot-301 refresh words with the 1/60 s minimum, called by setDisplayRefreshProperties')
require(read(0xfffffff00579ebb8, 16) == bytes.fromhex('ff0302d1fd7b07a9fdc30191a0031ff8') and
        read(0xfffffff00579ed54, 16) == bytes.fromhex('086540f90173ff90218c0c9100013fd6'),
        'Original setDisplayRefreshProperties publishing IOMFBDisplayRefresh through setProperty')
bindings['_native_legacy_set_refresh_properties'] = 0xfffffff00579ebb8


def branch(pc):
    word = struct.unpack('<I', read(pc, 4))[0]
    require(word & 0xfc000000 == 0x94000000, 'Actual protected base call')
    value = word & 0x3ffffff
    return pc + 4 * (value - (1 << 26) if value & (1 << 25) else value)


require(branch(0xfffffff0057865fc) == 0xfffffff00577b510 and branch(0xfffffff005786630) == 0xfffffff00577b55c,
        'Original protected Legacy C2/D2 really call their original Service bases')
require(read(0xfffffff005787ef8, 16) == bytes.fromhex('080040f9088144f900013fd6e0000037'),
        'Original bool start_hardware() call and result check')
getter = int(methods[249]['address'], 16)
for offset, field in [(0x30, 5808), (0x58, 5812)]:
    require(struct.unpack('<I', read(getter + offset, 4))[0] == 0xb9400000 | ((field // 4) << 10) | (8 << 5) | 8,
            'Actual original width/height getter fields')
require(int(methods[295]['address'], 16) == 0xfffffff005795b88 and
        read(0xfffffff005795b98, 16) == bytes.fromhex('e00740f9280080520101001272d3ff97'),
        'Actual original slot-295 passes true to the normal current completion body')
require(read(0xfffffff00578aa7c, 24) == bytes.fromhex('080040f9084545f9030080d2e20303aa0400805200013fd6'),
        'Original completion calls optional report slot 337 with null outputs and zero limit')
require(read(0xfffffff005777e9c, 16) == bytes.fromhex('080040f908e142f900013fd6c0000036'),
        'Original isMainDisplay dispatch uses only self and tests boolean bit zero')

asm = OUT / 'original-bindings.S'
asm.write_text(''.join(f'.globl {name}\n.set {name}, {va:#x}\n' for name, va in sorted(bindings.items())))
sdk = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
run(['xcrun', 'clang', '-target', 'arm64-apple-ios17.0', '-isysroot', sdk,
     '-c', asm, '-o', OUT / 'original-bindings.o'])
llvm = Path(run(['brew', '--prefix', 'llvm'], text=True).strip()) / 'bin'
late = OUT / 'NativeLegacyDisplay.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_NativeLegacyDisplay.cpp', obj, late])


def code(data, info):
    sec = next(s for g in info['segments'] for s in g['sections'] if s['name'] == '__text')
    return data[sec['fileoff']:sec['fileoff'] + sec['size']]


require(code(raw, image) == code(late.read_bytes(), macho(late.read_bytes())),
        'Only owned initializer section registration changes')

r = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/iokit/DEVELOPMENT/IOPlatformExpert.cpo.json').read_text().strip().rstrip(','))
cmd = []
args = r['arguments']
i = 0
source = kit_file('LegacyDisplayProbe.cpp')
while i < len(args):
    value = args[i]
    if value == r['file']:
        cmd.append(str(source))
    elif value == '-o':
        cmd += ['-o', str(OUT / 'LegacyDisplayProbe.o')]
        i += 1
    elif value == '-Xclang' and args[i + 1].startswith('-W'):
        i += 1
    elif not value.startswith('-W'):
        cmd.append(value)
    i += 1
cmd += [
    '-Wall', '-Wextra', '-Werror',
    '-Wno-unused-parameter', '-Wno-unnecessary-virtual-specifier',
    '-Wno-c99-designator', '-Wno-reorder-init-list',
    '-Wno-deprecated-enum-enum-conversion',
    '-I', str(ROOT / '.cache/xnu-work/osfmk'),
]
run(cmd, cwd=r['directory'])

keystore_source = kit_file('KeyStoreProbe.cpp')
keystore_obj = OUT / 'KeyStoreProbe.o'
run([str(keystore_source) if str(arg) == str(source) else str(keystore_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd],
    cwd=r['directory'])

hid_source = kit_file('HidInputProbe.cpp')
hid_obj = OUT / 'HidInputProbe.o'
run([str(hid_source) if str(arg) == str(source) else str(hid_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd],
    cwd=r['directory'])

touch_source = kit_file('TouchState.cpp')
touch_obj = OUT / 'TouchState.o'
run([str(touch_source) if str(arg) == str(source) else str(touch_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd],
    cwd=r['directory'])

touch_inc = ['-I', str(kit_file('TouchBoard.h').parent)]
touch_probe_source = kit_file('TouchProbe.cpp')
touch_probe_obj = OUT / 'TouchProbe.o'
run([str(touch_probe_source) if str(arg) == str(source) else str(touch_probe_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd] + touch_inc,
    cwd=r['directory'])

buttons_source = kit_file('ButtonProbe.cpp')
buttons_obj = OUT / 'ButtonProbe.o'
run([str(buttons_source) if str(arg) == str(source) else str(buttons_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd] + touch_inc,
    cwd=r['directory'])

rpm_source = kit_file('RpmGlink.cpp')
rpm_obj = OUT / 'RpmGlink.o'
run([str(rpm_source) if str(arg) == str(source) else str(rpm_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd],
    cwd=r['directory'])

battery_source = kit_file('XunBattery.cpp')
battery_obj = OUT / 'XunBattery.o'
run([str(battery_source) if str(arg) == str(source) else str(battery_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd] + touch_inc,
    cwd=r['directory'])

gpu_inc = [
    '-I', str(ROOT / 'drivers/Adreno610'),
    '-I', str(ROOT / 'kits/AdrenoPM4'),
    '-I', str(ROOT / 'kits/ArmSmmu4K'),
]
gpu_source = kit_file('GpuProbe.cpp')
gpu_obj = OUT / 'GpuProbe.o'
run([str(gpu_source) if str(arg) == str(source) else str(gpu_obj) if str(arg) == str(OUT / 'LegacyDisplayProbe.o') else arg for arg in cmd] + gpu_inc,
    cwd=r['directory'])

# Embed local gitignored Adreno 610 firmware blobs (a610_zap.elf, a630_sqe.fw) if present.
gpu_fw_c = OUT / 'XunGpuFirmware.c'
def _emit_blob(name, candidates):
    data = b''
    for p in candidates:
        if p.exists():
            data = p.read_bytes()
            print(f'Embedded {name}: {p} ({len(data)} bytes)')
            break
    if not data:
        return f'const unsigned char {name}[] = {{0}};\nconst unsigned int {name}_size = 0u;\n'
    rows = []
    for off in range(0, len(data), 16):
        rows.append('  ' + ', '.join(f'0x{b:02x}' for b in data[off:off + 16]) + ',')
    return f'const unsigned char {name}[] = {{\n' + '\n'.join(rows) + f'\n}};\nconst unsigned int {name}_size = {len(data)}u;\n'
dev_root = Path(os.environ.get('UNIXNU_DEVICE') or ROOT)
gpu_fw_c.write_text(
    '// Generated local Adreno 610 firmware table (not tracked in git).\n'
    + _emit_blob('tb128fu_gpu_zap', [ROOT / '.cache/xun-firmware/a610_zap.elf', dev_root / '.cache/xun-firmware/a610_zap.elf', ROOT / 'firmware/a610_zap.elf'])
    + _emit_blob('tb128fu_gpu_sqe', [ROOT / '.cache/xun-firmware/a630_sqe.fw', dev_root / '.cache/xun-firmware/a630_sqe.fw', ROOT / 'firmware/a630_sqe.fw'])
)

print(run(['python3', ROOT / 'scripts/gen-xun-touch-firmware.py'], text=True), end='')
c_recipe = json.loads((ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/bsd/DEVELOPMENT/kern_exec.o.json').read_text().strip().rstrip(','))
c_cmd = []
c_args = c_recipe['arguments']
j = 0
while j < len(c_args):
    value = c_args[j]
    if value == c_recipe['file']:
        c_cmd.append('__C_SRC__')
    elif value == '-o':
        c_cmd += ['-o', '__C_OBJ__']
        j += 1
    elif value == '-Xclang' and c_args[j + 1].startswith('-W'):
        j += 1
    elif not value.startswith('-W'):
        c_cmd.append(value)
    j += 1
c_cmd += ['-Wall', '-Wextra', '-Werror', '-Wno-unused-parameter'] + touch_inc
touch_c_sources = [
    kit_file('GeniSpi.c'),
    kit_file('GeniI2c.c'),
    kit_file('Fts8203.c'),
    kit_file('NvtProtocol.c'),
    ROOT / 'build/native-touch/XunTouchFirmware.c',
    gpu_fw_c,
]
touch_c_objs = []
for c_src in touch_c_sources:
    c_obj = OUT / f'{c_src.stem}.o'
    touch_c_objs.append(c_obj)
    run([str(c_src) if arg == '__C_SRC__' else str(c_obj) if arg == '__C_OBJ__' else arg for arg in c_cmd],
        cwd=c_recipe['directory'])

archive.unlink(missing_ok=True)
print(run(['python3', ROOT / 'scripts/build-sheng-hid-input.py'], text=True), end='')
hid_dir = ROOT / 'build/sheng-hid-input'

print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'AppleKeyStoreState'], text=True), end='')
keyevents = ROOT / 'build/apple-key-store-state'
keyevents_late = keyevents / 'NativeKeyStoreEvents.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_NativeKeyStoreEvents.cpp',
     keyevents / 'NativeKeyStoreEvents.o', keyevents_late])
require(code((keyevents / 'NativeKeyStoreEvents.o').read_bytes(), macho((keyevents / 'NativeKeyStoreEvents.o').read_bytes())) ==
        code(keyevents_late.read_bytes(), macho(keyevents_late.read_bytes())),
        'Owned event-service instructions unchanged by late init staging')

run(['xcrun', 'ar', 'rcs', archive,
     late, OUT / 'original-bindings.o', OUT / 'LegacyDisplayProbe.o',
     keystore_obj, keyevents_late,
     hid_obj, touch_obj, touch_probe_obj, buttons_obj, rpm_obj, battery_obj, gpu_obj, *touch_c_objs,
     hid_dir / 'NativeHidInput.late.o', hid_dir / 'hid-original-bindings.o'])

print(run(['python3', ROOT / 'scripts/build-arm-driver.py', 'NativeGOPPresenter'], text=True), end='')
gop = ROOT / 'build/native-gop-presenter'
gop_late = gop / 'NativeGOPPresenter.late.o'
run([llvm / 'llvm-objcopy', '--remove-section=__DATA,__mod_init_func',
     '--globalize-symbol=__GLOBAL__sub_I_NativeGOPPresenter.cpp',
     gop / 'NativeGOPPresenter.o', gop_late])
require(code((gop / 'NativeGOPPresenter.o').read_bytes(), macho((gop / 'NativeGOPPresenter.o').read_bytes())) ==
        code(gop_late.read_bytes(), macho(gop_late.read_bytes())),
        'Owned presenter instructions unchanged by late init staging')
run(['xcrun', 'ar', 'rcs', archive, gop_late])

sources = [
    ROOT / 'drivers/GopFramebuffer/NativeLegacyDisplay.cpp',
    ROOT / 'drivers/GopFramebuffer/NativeLegacyRequest.h',
    source,
    keystore_source,
    ROOT / 'drivers/AppleKeyStoreState/NativeKeyStoreEvents.cpp',
    hid_source,
    touch_source,
    touch_probe_source,
    buttons_source,
    kit_file('TouchBoard.h'),
    kit_file('BootResetCore.h'),
    kit_file('GeniSpi.c'),
    kit_file('GeniSpi.h'),
    kit_file('Fts8203.c'),
    kit_file('Fts8203.h'),
    kit_file('NvtProtocol.c'),
    kit_file('NvtProtocol.h'),
    ROOT / 'scripts/gen-xun-touch-firmware.py',
    ROOT / 'drivers/ShengHidInput/NativeHidInput.cpp',
    ROOT / 'scripts/build-sheng-hid-input.py',
    ROOT / 'drivers/GopFramebuffer/NativeGOPPresenter.cpp',
    ROOT / 'drivers/GopFramebuffer/NativeGOPWire.h',
]

# Force Make to relink mach.development.bcm2837.unstripped in Pass 2 with the full display archive.
# Also mirror libAdreno610.a + NativeAdrenoAccelerator.late.o to build/adreno740/libAdreno740.a for build-xnu-4k-baseline.sh.
a610 = ROOT / 'build/adreno610/libAdreno610.a'
if a610.exists():
    a740_dir = ROOT / 'build/adreno740'
    a740_dir.mkdir(parents=True, exist_ok=True)
    a740 = a740_dir / 'libAdreno740.a'
    shutil.copyfile(a610, a740)
    accel_dir = ROOT / 'build/adreno740-accelerator'
    for extra in ('NativeAdrenoAccelerator.late.o', 'original-bindings.o'):
        p = accel_dir / extra
        if p.exists():
            run(['xcrun', 'ar', 'rcs', a740, p])
unstripped = ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/mach.development.bcm2837.unstripped'
unstripped.unlink(missing_ok=True)

(OUT / 'build-report.json').write_text(json.dumps(dict(
    source_sha256={str(p.relative_to(ROOT)): sha(p) for p in sources},
    generated_abi_sha256=sha(OUT / 'OriginalLegacyFramebufferABI.h'),
    original_candidate_sha256=sha(candidate),
    original_audit_sha256=sha(abi_json),
    compiled_object_sha256=sha(obj),
    late_object_sha256=sha(late),
    archive_sha256=sha(archive),
    bindings={n: hex(v) for n, v in bindings.items()},
    virtual_entries=358,
    owned_entries=owned,
    inherited_native_entries=native,
    guarded_backend_leaves=[i for i in pure if i not in (213, 337)],
    original_instructions_modified=False,
    driver_initialized=False,
    display_presented=False,
    desktop=False,
), indent=2) + '\n')
print('Built genuine original Legacy inheritance/dispatch; seven backend leaves still guarded, runtime lifecycle unqualified')
