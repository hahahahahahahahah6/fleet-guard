import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fleet_guard import cli, config, diagnostics, disk, hooks, ledger, procutil, watchdog


class Regressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = dict(config.DEFAULTS, state_dir=self.tmp.name, kill_grace_s=0)

    def test_foreground_and_invalid_hooks(self):
        with mock.patch.object(procutil, 'procs_with_env', side_effect=AssertionError):
            self.assertEqual(hooks.pretooluse({'tool_input': {}}, self.cfg), 0)
            self.assertEqual(hooks.pretooluse([], self.cfg), 0)
            self.assertEqual(hooks.sessionend({}, self.cfg), 0)
        with mock.patch('sys.stdin', io.StringIO('[1]')):
            self.assertEqual(hooks._read_input(), {})

    def test_roots_and_protected(self):
        with mock.patch.object(procutil, 'ancestor_pids', return_value={10}):
            self.assertEqual([p['pid'] for p in hooks._roots([{'pid':10,'ppid':1}, {'pid':20,'ppid':1}, {'pid':21,'ppid':20}])], [20])
        self.assertIn('refused', procutil.kill_tree(os.getpid(), 0))
        self.assertIn('refused', procutil.kill_tree(1, 0))
        self.assertEqual(procutil.subtree_pids(2, {2:[3,3], 3:[2]}), [3,2])
        for pid in (True, 0, -1, '1'):
            self.assertFalse(procutil.is_alive(pid))
        self.assertIsInstance(procutil.process_start_time(os.getpid()), int)

    def test_config_validation_and_lookup(self):
        Path(self.tmp.name, 'config.json').write_text('\ufeff' + json.dumps({'bg_quota':'4','scratch_dirs':'abc','disk_quarantine':'false','stall_timeout_s':'nan'}), encoding='utf8')
        with mock.patch.dict(os.environ, {'FLEET_GUARD_STATE_DIR':self.tmp.name}, clear=True):
            cfg = config.load()
        self.assertEqual(cfg['bg_quota'], 4)
        self.assertEqual(cfg['scratch_dirs'], ['abc'])
        self.assertFalse(cfg['disk_quarantine'])
        self.assertEqual(cfg['stall_timeout_s'], config.DEFAULTS['stall_timeout_s'])
        self.assertEqual(config.sanitize({'bg_quota':True})['bg_quota'], config.DEFAULTS['bg_quota'])

    def test_ledger_bad_lines(self):
        ledger.path(self.cfg).write_bytes(b'\xef\xbb\xbf{"a":1}\n\xff\n[]\nno\n{"b":2}\n')
        self.assertEqual(ledger.tail(0, self.cfg), [])
        self.assertEqual(ledger.tail(10, self.cfg), [{'a':1},{'b':2}])
        self.assertEqual(ledger.append('x', 5, 'hello', self.cfg)['details'], {'value':'hello'})

    def test_watch_invalid_and_reuse(self):
        pid = os.getpid()
        path = Path(self.tmp.name, 'watch.json')
        path.write_text(json.dumps({'bad': [], str(pid): {'pid':pid, 'log':'/no-file', 'added':0, 'timeout':'nan', 'start_time':-1}}))
        with mock.patch.object(procutil, 'kill_tree', side_effect=AssertionError):
            actions = watchdog.check_once(self.cfg)
        self.assertEqual({a['action'] for a in actions}, {'deregister-invalid','deregister-pid-reused'})
        self.assertEqual(watchdog.list_entries(self.cfg), [])
        with self.assertRaises(ValueError): watchdog.add(pid, 'log', cfg=self.cfg)
        with self.assertRaises(ValueError): watchdog.daemon(float('nan'), self.cfg)

    def test_watch_preserves_concurrent_add(self):
        path = Path(self.tmp.name, 'watch.json')
        path.write_text(json.dumps({'bad': None}))
        original = watchdog._load_watch
        calls = [0]
        def load(cfg):
            calls[0] += 1
            if calls[0] == 2:
                path.write_text(json.dumps({'bad':None, '99':{'pid':99, 'log':'x', 'added':1}}))
            return original(cfg)
        with mock.patch.object(watchdog, '_load_watch', side_effect=load):
            watchdog.check_once(self.cfg)
        self.assertIn('99', json.loads(path.read_text()))

    def test_disk_hardlinks_symlinks_and_refusal(self):
        root = Path(self.tmp.name, 'scratch'); root.mkdir()
        (root/'f').write_bytes(b'12345')
        os.link(root/'f', root/'g')
        os.symlink('f', root/'link')
        os.mkfifo(root/'fifo')
        self.assertEqual(disk.du_bytes(str(root)), 6)
        cfg = dict(self.cfg, scratch_dirs=[self.tmp.name], disk_max_bytes=0, disk_min_free_bytes=10**30, disk_quarantine=True)
        alerts = disk.check(cfg)
        self.assertEqual({x['kind'] for x in alerts}, {'over-limit', 'low-free'})
        self.assertIn('quarantine_error', alerts[0])
        self.assertTrue(Path(self.tmp.name).exists())

    def test_diagnostics_unique(self):
        a = diagnostics.snapshot(os.getpid(), self.tmp.name)
        b = diagnostics.snapshot(os.getpid(), self.tmp.name)
        self.assertNotEqual(a, b)
        self.assertNotIn('\0', json.loads(a.read_text())['cmdline'])
        self.assertIsNone(diagnostics.snapshot(True, self.tmp.name))

    def test_cli_errors_and_version(self):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src'))
        def run(*args):
            return subprocess.run([sys.executable, '-m', 'fleet_guard', *args], env=env, capture_output=True, text=True)
        self.assertIn('0.2.0', run('--version').stdout)
        for args in [('ledger','-n','0'), ('daemon','--interval','nan'), ('run','--session','s'), ('watch','add','--pid','0','--log','x')]:
            self.assertEqual(run(*args).returncode, 2)
        self.assertEqual(run('run','--session','s','--','no-such-command-xyz').returncode, 127)
        self.assertEqual(run('run','--session','s','--','echo','--','hi').stdout.strip(), '-- hi')
        self.assertEqual(run('watch','list','--state-dir',self.tmp.name).returncode, 0)
        self.assertEqual(run('watch','rm','--pid','999999','--state-dir',self.tmp.name).stdout.strip(), 'not watched')
