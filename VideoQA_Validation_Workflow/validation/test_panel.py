import json
import tempfile
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from panel import Panel, round_progress


class PanelTest(unittest.TestCase):
    def test_running_queue_accepts_another_video_once(self):
        panel = Panel.__new__(Panel)
        panel.lock = threading.RLock()
        panel.running = True
        panel.queue = [{'name': 'first.zip', 'status': '运行中'}]
        panel.pending = []
        panel.worker_count = 1
        with patch('panel.threading.Thread') as thread, patch('panel.read', return_value={'video_workers': 1}):
            panel.submit([('second.zip', ['start', 'second.zip'])], False, append=True)
            with self.assertRaises(ValueError):
                panel.submit([('second.zip', ['start', 'second.zip'])], False, append=True)
            thread.assert_not_called()
        self.assertEqual([row['status'] for row in panel.queue], ['运行中', '排队'])
        self.assertEqual(len(panel.pending), 1)

    def test_progress_counts_saved_judgments_and_keeps_provisional_verdict(self):
        instances = [{'grade': {'answer': 'private'}, 'human_review_required': True},
                     {'human_review_required': False}]
        detail = {'models': [{'model': 'argon', 'rounds': [
            {'round': 1, 'attempted': True, 'units': [{'instances': instances}],
             'auto_outcome': 'incomplete', 'verified_outcome': 'incomplete'},
            {'round': 2, 'attempted': True, 'units': [{'instances': instances[:1]}],
             'auto_outcome': 'failure', 'verified_outcome': 'incomplete'}]}]}
        first, second = round_progress(detail)['argon']
        self.assertEqual((first['graded'], first['total'], first['pending']), (1, 2, 1))
        self.assertEqual((second['auto'], second['verified']), ('failure', 'incomplete'))
        self.assertNotIn('private', str(second))

    def test_change_workers_preserves_settings_and_rejects_invalid_values(self):
        panel = Panel.__new__(Panel)
        panel.lock = threading.RLock()
        panel.running = False
        with tempfile.TemporaryDirectory() as directory, patch('panel.BASE', Path(directory)):
            path = Path(directory) / 'config' / 'settings.json'
            path.parent.mkdir()
            path.write_text(json.dumps({'workers': 4, 'max_requests': 600}), encoding='utf-8')
            panel.action('workers', {'workers': 8})
            for value in [0, 17, 8.5, True, '8']:
                with self.assertRaises(ValueError):
                    panel.action('workers', {'workers': value})
            panel.running = True
            with self.assertRaises(ValueError):
                panel.action('workers', {'workers': 10})
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'workers': 8, 'max_requests': 600})

    def test_video_dispatch_starts_at_most_configured_workers(self):
        panel = Panel.__new__(Panel)
        panel.lock = threading.RLock()
        panel.running = False
        panel.queue = []
        panel.pending = []
        panel.worker_count = 0
        with patch('panel.threading.Thread') as thread, patch('panel.read', return_value={'video_workers': 2}):
            panel.submit([(f'{i}.zip', ['start', str(i)]) for i in range(3)], False, append=True)
            self.assertEqual(thread.return_value.start.call_count, 2)
            self.assertEqual(panel.worker_count, 2)
            self.assertEqual(len(panel.pending), 3)

    def test_stop_marks_only_requested_running_video(self):
        panel = Panel.__new__(Panel)
        panel.lock = threading.RLock()
        panel.queue = [{'id': 'a', 'name': 'one.zip', 'status': '运行中', 'can_stop': True},
                       {'id': 'b', 'name': 'two.zip', 'status': '运行中', 'can_stop': True}]
        with tempfile.TemporaryDirectory() as directory, patch('panel.BASE', Path(directory)), patch.object(panel, 'log') as log:
            (Path(directory)/'jobs').mkdir()
            panel.action('stop', {'id': 'a'})
            panel.action('stop', {'id': 'a'})
            self.assertTrue(panel.stop_path('a').is_file())
            self.assertFalse(panel.stop_path('b').exists())
            self.assertEqual(panel.queue[0]['status'], '正在终止')
            self.assertEqual(panel.queue[1]['status'], '运行中')
            log.assert_called_once()

    def test_review_can_queue_while_another_video_runs(self):
        panel = Panel.__new__(Panel)
        panel.lock = threading.RLock()
        panel.running = True
        panel.queue = [{'name': 'other.zip', 'status': '运行中'}]
        panel.pending = []
        panel.worker_count = 1
        with patch.object(panel, 'job', return_value=(None, {'id':'026','input_filename':'026.zip'})),              patch('panel.read', return_value={'video_workers':1}):
            self.assertEqual(panel.action('finish', {'id':'026'}), {'ok':True})
        self.assertEqual(panel.pending[0][1], ['finish','026'])
        self.assertEqual(panel.queue[-1]['status'], '排队')
