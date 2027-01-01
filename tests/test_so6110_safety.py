"""Offline SO6110 regressions. No driver, hardware, services or real PnP actions."""
import contextlib
import ctypes as C
import io
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import gpio_signed as hw
import gpu_domain as domain
import gpu_modes
import gpu_performance
import gpu_power as power
import gpu_runtime
import gpu_switch
import rail_telemetry as rail


class TransportSafety(unittest.TestCase):
    def memory(self):
        data = C.create_string_buffer(hw.GPP9_SIZE)
        self.data = data
        obj = object.__new__(hw.InpOutTransport)
        obj.handle = obj.section = None
        obj._region = 'gpp9'
        obj._address = C.addressof(data) - hw.GPP9_BASE % hw.READ_ALIGN
        struct.pack_into('<I', data, 0, hw.GPP9_VENDOR_DEVICE)
        struct.pack_into('<I', data, 0x64, 0x84)
        struct.pack_into('<HH', data, 0x68, 64, 61572)
        return obj

    def test_telemetry_agrees_with_control_without_byte_copy(self):
        obj = self.memory()
        with patch.object(C, 'string_at', side_effect=AssertionError('byte copy')):
            raw = obj.read_block()
            info = rail.decode_gpp9(raw)
            self.assertTrue(info['identity_ok'])
            self.assertEqual(info['link_status']['raw'], obj.read_gpp9_u16(0x6a))
            self.assertEqual(info['link_status']['width_code'], 8)
            self.assertEqual(info['link_status']['speed_code'], 4)
            self.assertTrue(info['link_status']['link_up'])
            self.assertEqual(raw[8:0x54], bytes(0x54-8))

    def test_all_ones_never_become_valid(self):
        obj = self.memory()
        struct.pack_into('<H', self.data, 0x6a, 65535)
        with self.assertRaises(hw.GpioError):
            obj.read_gpp9_u16(0x6a)
        self.assertFalse(rail._link_sample(lambda *_:obj.read_block(), 'fixture')['available'])
        struct.pack_into('<I', self.data, 0, 0xffffffff)
        self.assertEqual(obj.read_block(), b'\xff'*4 + bytes(hw.GPP9_SIZE-4))

    def test_tpnv_failure_does_not_discard_gpp9(self):
        raw = self.memory().read_block()
        result = rail.snapshot(identity={'target_root_identity':'CONFIRMED'},
                               reader=Mock(side_effect=[raw, OSError('tpnv')]))
        self.assertTrue(result['available'])
        self.assertFalse(result['tpnv_available'])
        self.assertEqual(gpu_performance._gpp9_summary(result)['width'], 8)

    def test_mapping_rejected_if_too_short(self):
        obj = self.memory()
        def bad_map(handle, code, req, size, out, cap, count, unused):
            req._obj.address = 0x10000
            req._obj.length = 1
            count._obj.value = size
            return True
        obj._ioctl = bad_map
        with self.assertRaises(hw.GpioError):
            obj._map()

    def test_unmap_fault_closes_handle_once(self):
        for failure in (False, OSError('unmap')):
            obj = self.memory()
            obj.handle = 9
            obj._close = Mock(return_value=True)
            obj._ioctl = Mock(side_effect=[failure])
            with self.assertRaises(hw.GpioError):
                obj.close()
            obj.close()
            obj._close.assert_called_once_with(9)
            self.assertIsNone(obj._address)

    def test_close_failure_preserves_primary_error(self):
        resource = Mock()
        resource.close.side_effect = OSError('cleanup')
        with self.assertRaisesRegex(ValueError, 'primary') as caught:
            with hw.InpOutGpio(transport=resource):
                raise ValueError('primary')
        self.assertIn('cleanup', caught.exception.__notes__[0])

    def test_vbs_and_unknown_block_before_device_open(self):
        with patch.object(hw, 'supported', return_value=True), patch.object(hw,'inpout_problem',return_value=''), \
                patch.object(hw.C, 'WinDLL') as dll, patch.object(hw, '_vbs_status') as status:
            for value in (1, 2, ValueError('unknown')):
                status.side_effect = [value]
                with self.assertRaisesRegex(hw.GpioError, 'VBS'):
                    hw.open_gpp9_link()
            dll.assert_not_called()
            status.side_effect = [0]
            self.assertEqual(hw.backend_problem(), '')

    def test_cli_read_only(self):
        with patch.object(hw, 'InpOutGpio') as gpio, contextlib.redirect_stderr(io.StringIO()):
            for action in ('cut','restore'):
                with self.assertRaises(SystemExit):
                    hw._main([action])
            gpio.assert_not_called()


class FakeLink:
    def __init__(self):
        self.ctrl = 64
        self.up = True
        self.down_timeout = self.up_timeout = False
        self.width = 8
        self.writes = []
        self.now = 0

    def sleep(self, delta):
        self.now += delta

    def read_gpp9_u16(self, offset):
        return {0x62:0, 0x68:self.ctrl, 0x70:0x1028,
                0x6a:(0x2004 + 16*self.width if self.up else 0x81)}[offset]

    def write_gpp9_u16(self, offset, value):
        assert offset == 0x68 and value in (64,80)
        self.ctrl = value
        self.writes.append(value)
        self.up = self.down_timeout if value == 80 else not self.up_timeout

    def close(self):
        pass


class PowerSafety(unittest.TestCase):
    def setUp(self):
        self.link = FakeLink()
        self.active = dict(action='cut',status='completed',op_id='A',pending_restore=True)
        self.dom = self.enterContext(patch.object(power,'gpu_domain'))
        self.dom.verify_restore_target.return_value = dict(has_pending=True, root_instance='root',op_id='A')
        self.dom.read_session.return_value = dict(pending=True,op_id='A')
        self.dom.prepare.return_value = self.dom.validate_gpio_only.return_value = {'root_stopped':True}
        self.dom.restore.return_value = {'status':'restored'}
        self.pins = dict(available=True,gpio9=0xd5,gpio40=0xc5)
        self.gpio = Mock()
        low, high = {9:0x94,40:0x84}, {9:0xd5,40:0xc5}
        self.gpio.cut.return_value = dict(before=high,after=low)
        self.gpio.restore.return_value = dict(before=low,after=high)
        self.report = dict(can_cut=True,can_cut_gpio_only=True,blocking_reasons=[],
                           gpio_only_blocking_reasons=[],gpio=self.pins,identity={},security={},pci_functions=[])
        def stub(mod,name,**kw):
            return self.enterContext(patch.object(mod,name,**kw))
        stub(gpu_modes,'operation_lock',new=contextlib.nullcontext)
        stub(gpu_runtime,'_firmware_gate',return_value={'allowed':True})
        stub(gpu_runtime,'_op_store',return_value=Mock(read=lambda:self.active))
        stub(hw,'backend_problem',return_value='')
        stub(hw,'supported',return_value=True)
        stub(hw,'snapshot',return_value=self.pins)
        stub(hw,'InpOutGpio',return_value=contextlib.nullcontext(self.gpio))
        stub(gpu_performance,'load_baseline',return_value={'expected_width':8})
        stub(power,'_latest_cut',return_value=None)
        self.log=stub(power,'_save_record',return_value='mock.json')
        stub(power,'_diagnose',return_value=self.report)
        stub(power,'_display_state',return_value=(True,True,True,False))
        stub(power.display_paths,'snapshot',return_value={'active_paths_known':True})
        stub(power,'_rail_telemetry',return_value={'available':False})
        stub(power,'_wait_link_down',return_value={'available':False})
        stub(power,'_gpp9_link',side_effect=lambda:hw.Gpp9LinkControl(
            self.link,sleep=self.link.sleep,clock=lambda:self.link.now))

    def cut(self):
        return power.cut(op_id='A',performance_baseline={'expected_width':8})

    def low(self):
        self.pins.update(gpio9=0x94,gpio40=0x84)
        self.link.ctrl,self.link.up = 80,False

    def test_cut_restore_sequence(self):
        self.assertEqual(self.cut()['record']['status'],'applied')
        self.dom.mark_power_phase.assert_called_with('A','off_confirmed')
        self.low()
        result = power.restore(expected_op_id='A')
        self.assertEqual(result['record']['status'],'applied')
        self.assertEqual(self.link.writes,[80,64])
        self.gpio.cut.assert_called_once()
        self.gpio.restore.assert_called_once()
        self.dom.restore.assert_called_once()

    def test_independent_timeout_vetoes_cut(self):
        power._wait_link_down.return_value = dict(available=True, timed_out=True, link_down=False)
        with self.assertRaisesRegex(RuntimeError,'遥测'):
            self.cut()
        self.gpio.cut.assert_not_called()
        self.assertEqual(self.link.writes,[80,64])

    def test_independent_disable_conflict_vetoes_cut(self):
        power._wait_link_down.return_value = dict(available=True, link_down=True,
            gpp9=dict(link_control=dict(link_disable=False)))
        with self.assertRaisesRegex(RuntimeError,'遥测'):
            self.cut()
        self.gpio.cut.assert_not_called()

    def test_independent_agreement_allows_cut(self):
        power._wait_link_down.return_value = dict(available=True, link_down=True,
            gpp9=dict(link_control=dict(link_disable=True)))
        self.assertEqual(self.cut()['record']['status'],'applied')
        self.gpio.cut.assert_called_once()

    def test_poll_error_does_not_claim_unconfirmed_write(self):
        with patch.object(hw.Gpp9LinkControl,'disable_link',side_effect=RuntimeError('poll error')):
            with self.assertRaisesRegex(RuntimeError,'poll error'):
                self.cut()
        self.gpio.cut.assert_not_called()
        self.assertEqual(self.link.writes,[])
        self.dom.restore.assert_not_called()

    def test_disable_timeout_undoes_owned_change_only(self):
        self.link.down_timeout = True
        with self.assertRaisesRegex(RuntimeError,'断链超时'):
            self.cut()
        self.assertEqual(self.link.writes,[80,64])
        self.gpio.cut.assert_not_called()
        self.dom.restore.assert_called_once()

    def test_preexisting_disable_but_link_up(self):
        self.link.ctrl = 80
        with self.assertRaisesRegex(RuntimeError,'断链超时'):
            self.cut()
        self.gpio.cut.assert_not_called()
        self.assertEqual(self.link.writes,[])
        self.dom.restore.assert_not_called()

    def test_link_reappears_while_journaling(self):
        def save(*args):
            self.link.up = True
            return 'mock.json'
        self.log.side_effect = save
        with self.assertRaisesRegex(RuntimeError,'最终链路'):
            self.cut()
        self.gpio.cut.assert_not_called()

    def test_failed_rollback_keeps_domain_stopped(self):
        self.link.up_timeout = True
        self.log.side_effect = ['mock.json', OSError('disk'), OSError('disk')]
        with self.assertRaises(RuntimeError) as caught:
            self.cut()
        self.assertFalse(caught.exception.domain_restored)
        self.dom.restore.assert_not_called()
        self.gpio.cut.assert_not_called()

    def test_disk_error_preserves_attempted_flag(self):
        self.log.side_effect = ['mock.json','mock.json',OSError('disk'),OSError('again')]
        with self.assertRaisesRegex(RuntimeError,'disk') as caught:
            self.cut()
        self.assertTrue(caught.exception.gpio_attempted)
        self.dom.restore.assert_not_called()
        self.gpio.cut.assert_called_once()

    def test_up_timeout_keeps_domain_stopped(self):
        self.low()
        self.link.up_timeout = True
        with self.assertRaisesRegex(RuntimeError,'链路未恢复'):
            power.restore()
        self.dom.restore.assert_not_called()

    def test_x4_retry_once_with_warning(self):
        self.low()
        self.link.width=4
        result=power.restore()
        self.assertEqual(self.link.writes,[64,80,64])
        self.assertIn('×4',result['warnings'][0])

    def test_failed_width_retry_keeps_domain_stopped(self):
        self.low()
        self.link.width=4
        self.link.down_timeout=True
        with self.assertRaisesRegex(RuntimeError,'重试断链超时'):
            power.restore()
        self.dom.restore.assert_not_called()

    def test_bad_pins_do_not_reset(self):
        for pair in ((0,0),(255,255),(0xd5,0x84),(0x94,0xc5)):
            self.pins.update(gpio9=pair[0],gpio40=pair[1])
            with self.assertRaises(RuntimeError):
                power.restore()
        self.gpio.restore.assert_not_called()
        self.assertEqual(self.link.writes,[])

    def test_owner_conflict_before_power(self):
        self.low()
        with self.assertRaisesRegex(RuntimeError,'同一轮'):
            power.restore(expected_op_id='B')
        self.gpio.restore.assert_not_called()
        self.dom.mark_power_phase.assert_not_called()

    def test_restore_requires_stopped_devices(self):
        self.low()
        self.dom.require_stopped_for_power.side_effect=RuntimeError('running')
        with self.assertRaisesRegex(RuntimeError,'running'):
            power.restore()
        self.gpio.restore.assert_not_called()

    def test_manual_reassert_rejects_pnp_only(self):
        self.active['action']='disable'
        with self.assertRaisesRegex(RuntimeError,'禁止补拉'):
            power.cut_gpio_only()
        self.gpio.cut.assert_not_called()

    def test_resume_only_confirmed_on_same_boot(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'session.json'
            record=dict(version=1,pending=True,root_stopped=True,boot_id='boot',op_id='A',status='prepared')
            fn=Mock()
            for phase,boot in [('cutting','boot'),('restoring','boot'),('off_confirmed','old'),('off_confirmed','boot')]:
                path.write_text(json.dumps(dict(record,power_phase=phase)),encoding='utf8')
                res=power.reassert_after_resume(session_path=path,boot_id_provider=lambda:boot,
                    gpio_provider=lambda:self.pins,cut_fn=fn)
                self.assertEqual(res['action'],'cut' if phase=='off_confirmed' and boot=='boot' else 'skipped')
            fn.assert_called_once()


class JournalIntegration(unittest.TestCase):
    root = r'PCI\VEN_1022&DEV_150B&SUBSYS_300E1A58&REV_00\PORT'
    gpu = r'PCI\VEN_10DE&DEV_2C58&SUBSYS_300E1A58&REV_A1\GPU'
    audio = r'PCI\VEN_10DE&DEV_22E9&SUBSYS_000010DE&REV_A1\AUDIO'

    def setUp(self):
        import gpu_capabilities
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.store = gpu_capabilities.ActiveOpStore(tmp/'op.json')
        self.store.write(dict(status='in_progress',op_id='A',action='cut',pending_restore=True))
        self.identity = dict(target_root_identity='CONFIRMED',target_root=[
            dict(InstanceId=self.root,LocationPaths=['PCIROOT(0)#PCI(0301)'],parent_instance=r'ACPI\PNP0A08\0')])
        self.on = {self.root:True,self.gpu:False,self.audio:True}
        def status(i):
            if not self.on[self.root] and i != self.root:
                raise gpu_runtime.GpuError('missing',configret=gpu_runtime.CR_NO_SUCH_DEVNODE)
            return dict(status_known=True,started=self.on[i],has_problem=not self.on[i],
                        problem_code=0 if self.on[i] else 22,disableable=True)
        def tree(_):
            rows = [dict(instance_id=i,**status(i)) for i in (self.gpu,self.audio)] if self.on[self.root] else []
            return dict(known=True,functions=rows)
        api=Mock()
        api._locate.side_effect=lambda i:i
        api._status.side_effect=status
        api.set_enabled.side_effect=lambda i,on:self.on.update({i:on}) or 0
        self.levels={hw.PINS[9]:0xd5,hw.PINS[40]:0xc5}
        self.writes=[]
        def write(offset,value):
            self.writes.append((offset,value & 0xc0))
            self.levels[offset]=(value & ~1) | int(bool(value & 64))
        self.io=Mock(read=self.levels.__getitem__,write=write)
        self.delays=[]
        def pins():
            return dict(available=True,gpio9=self.levels[hw.PINS[9]],gpio40=self.levels[hw.PINS[40]])
        self.ctrl=domain.Controller(devices=api,path=tmp/'session.json',sleep=lambda _:None,
            functions_provider=tree,identity_provider=lambda:self.identity,boot_id_provider=lambda:'boot',
            firmware_gate=lambda:{'allowed':True},gpio_provider=pins)
        self.link=FakeLink()
        self.enterContext(patch.object(domain,'_controller',self.ctrl))
        self.enterContext(patch.object(domain.device_identity,'get_identity',return_value=self.identity))
        self.enterContext(patch.object(gpu_runtime,'_op_store',return_value=self.store))
        self.enterContext(patch.object(gpu_runtime,'_firmware_gate',return_value={'allowed':True}))
        self.enterContext(patch.object(gpu_modes,'operation_lock',contextlib.nullcontext))
        self.enterContext(patch.object(power,'__file__',str(tmp/'gpu_power.py')))
        self.enterContext(patch.object(power,'functions_snapshot',side_effect=tree))
        self.enterContext(patch.object(power,'security_snapshot',return_value={
            'test_signing':False,'secure_boot_registry':True}))
        self.enterContext(patch.object(power.gpu_power_state,'snapshot',return_value={}))
        self.enterContext(patch.object(power.display_paths,'snapshot',return_value={'active_paths_known':True}))
        self.enterContext(patch.object(power,'_display_state',return_value=(True,True,True,False)))
        self.enterContext(patch.object(power,'_wait_link_down',return_value={'available':False}))
        self.enterContext(patch.object(power,'_rail_telemetry',return_value={'available':False}))
        self.enterContext(patch.object(hw,'supported',return_value=True))
        self.enterContext(patch.object(hw,'backend_problem',return_value=''))
        self.enterContext(patch.object(hw,'snapshot',side_effect=pins))
        gpio_class=hw.InpOutGpio
        self.enterContext(patch.object(hw,'InpOutGpio',side_effect=lambda:gpio_class(self.io,self.delays.append)))
        self.enterContext(patch.object(power,'_gpp9_link',side_effect=lambda:hw.Gpp9LinkControl(
            self.link,sleep=self.link.sleep,clock=lambda:self.link.now)))
        self.enterContext(patch.object(gpu_performance,'load_baseline',return_value={'expected_width':8}))

    def cycle_off(self):
        power.cut(op_id='A',performance_baseline={'available':True})
        self.store.write(dict(self.store.read(),status='completed'))
        self.assertEqual(self.ctrl._load()['power_phase'],'off_confirmed')
        self.assertFalse(self.on[self.root])
        self.assertFalse(self.on[self.audio])

    def test_real_journal_and_gpio_timing(self):
        self.cycle_off()
        power.restore(expected_op_id='A')
        self.assertFalse(self.ctrl._load()['pending'])
        self.assertEqual(self.on,{self.root:True,self.audio:True,self.gpu:False})
        self.assertEqual(self.delays,[0.001,0.1,0.25,0.75,0.001,0.007,0.1,0.25,0.75])
        self.assertEqual(self.writes,[(hw.PINS[p],state) for p,state in
            [(40,128),(9,128),(40,128),(9,192),(40,192)]])

    def test_wake_reassert_and_recover_same_operation(self):
        self.cycle_off()
        self.levels.update({hw.PINS[9]:0xd5,hw.PINS[40]:0xc5})
        self.assertEqual(power.cut_gpio_only()['op_id'],'A')
        self.assertEqual(self.link.writes,[80])
        power.restore(expected_op_id='A')
        self.assertEqual(self.link.writes,[80,64])

    def test_incomplete_session_blocks_restore_before_pins(self):
        self.cycle_off()
        original = self.ctrl._load()
        for key in ('pending', 'op_id', 'boot_id'):
            with self.subTest(key=key):
                bad = original.copy()
                del bad[key]
                self.ctrl._save(bad)
                with self.assertRaises(RuntimeError):
                    power.restore(expected_op_id='A')
                self.assertEqual(len(self.writes),2)

    def test_missing_boot_blocks_new_domain_before_device_changes(self):
        self.ctrl._production_devices = True
        self.ctrl.boot_id_provider = lambda: None
        with self.assertRaisesRegex(RuntimeError,'启动会话'):
            power.cut(op_id='A',performance_baseline={'available':True})
        self.assertEqual(self.writes,[])
        self.assertEqual(self.link.writes,[])
        self.assertTrue(self.on[self.root] and self.on[self.audio])

    def test_mismatched_session_blocks_restore_before_pins(self):
        self.cycle_off()
        self.store.write(dict(self.store.read(),op_id='B'))
        with self.assertRaises(RuntimeError):
            power.restore()
        self.assertEqual(len(self.writes),2)
        self.assertEqual(self.ctrl._load()['power_phase'],'off_confirmed')

    def test_failed_restore_revokes_reassertion(self):
        self.cycle_off()
        self.link.up_timeout=True
        with self.assertRaises(RuntimeError):
            power.restore(expected_op_id='A')
        self.assertEqual(self.ctrl._load()['power_phase'],'restoring')
        with self.assertRaises(RuntimeError):
            power.cut_gpio_only()
        self.assertEqual(len(self.writes),5)
        self.link.up_timeout=False
        self.link.up=True
        power.restore(expected_op_id='A')
        self.assertEqual(len(self.writes),5)

    def test_stopped_gpu_alone_never_authorizes_manual_cut(self):
        self.on[self.audio]=False
        with self.assertRaises(RuntimeError):
            self.ctrl.validate_gpio_only(dict(identity=self.identity,op_id='A'))
        self.assertEqual(self.writes,[])

    def test_unknown_error_keeps_driver_disabled(self):
        owner=Mock()
        op=dict(stages=[],driver_disabled_by_op=True,initial_state='enabled')
        with patch.object(gpu_switch,'_snapshot_fast',return_value={}):
            gpu_switch.OffPlan._handle_power_failure(owner,OSError('uncertain'),op,None,{})
        owner._recover_driver_and_services.assert_not_called()
        self.assertTrue(op['gpio_attempted'])

    def test_journal_write_error_is_visible(self):
        owner=Mock()
        owner.op_store.write.side_effect=OSError('full')
        op=dict(op_id='A',action='cut',initial_instance=self.gpu,initial_state='enabled')
        with self.assertRaisesRegex(RuntimeError,'full'):
            gpu_switch.So6110CutAdapter._write_op(owner,op,status='in_progress',
                driver_disabled=False,power_backend=None)
