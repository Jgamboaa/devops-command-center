import io
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from rich.console import Console
from dashboard import (
    DEFAULT_SERVICES, Dashboard, HttpResult, docker_info, gpu_info, hardware_temperatures,
    http_check, http_state, nvidia_present, parse_args, service_states,
)


def render_snapshot(app, width, height):
    stream = io.StringIO()
    console = Console(file=stream, width=width, height=height, color_system=None)
    console.print(app.render(width, height))
    return stream.getvalue()


class DashboardTests(unittest.TestCase):
    def test_gpu_csv(self):
        with patch('dashboard.cmd', return_value=('NVIDIA GeForce RTX 3070 Laptop GPU, 12, 350, 8192, 37, 10.2\n', None)):
            gpu, error = gpu_info(0)
        self.assertIsNone(error)
        self.assertEqual(gpu['total'], 8192)
        self.assertEqual(gpu['temp'], 37)
        self.assertEqual(gpu['power'], 10.2)

    def test_gpu_missing(self):
        with patch('dashboard.cmd', return_value=('', 'No device')):
            self.assertEqual(gpu_info(0), (None, 'No device'))

    def test_pci_detection_ignores_non_graphics_nvidia_devices(self):
        with TemporaryDirectory() as directory:
            devices = Path(directory)
            device = devices / '0000:01:00.0'
            device.mkdir()
            (device / 'vendor').write_text('0x10de\n')
            (device / 'class').write_text('0x040300\n')
            self.assertFalse(nvidia_present(devices))
            (device / 'class').write_text('0x030200\n')
            self.assertTrue(nvidia_present(devices))

    def test_temperatures_use_cpu_package_and_gpu_die_readings(self):
        def sensor(label, current):
            return SimpleNamespace(label=label, current=current)

        sensors = {
            'coretemp': [sensor('Package id 0', 56), sensor('Package id 1', 61), sensor('Core 1', 65)],
            'amdgpu': [sensor('edge', 42), sensor('junction', 53), sensor('mem', 72)],
            'xe': [sensor('pkg', 38), sensor('vram', 71)],
            'nvme': [sensor('Composite', 68)],
        }
        with patch('dashboard.psutil.sensors_temperatures', return_value=sensors):
            self.assertEqual(hardware_temperatures(), (61, {'AMD': 42, 'Intel': 38}))

        sensors = {'k10temp': [sensor('Tctl', 75), sensor('Tdie', 55)]}
        with patch('dashboard.psutil.sensors_temperatures', return_value=sensors):
            self.assertEqual(hardware_temperatures(), (55, {}))

        with patch('dashboard.psutil.sensors_temperatures', return_value={'acpitz': [sensor('', 47)]}):
            self.assertEqual(hardware_temperatures(), (None, {}))

    def test_docker_json(self):
        with patch('dashboard.cmd', return_value=('''{"Names":"app-redis-1","State":"running","Status":"Up 2 hours (healthy)","Image":"redis:7"}\n''', None)):
            rows, error = docker_info()
        self.assertIsNone(error)
        self.assertEqual(rows[0]['State'], 'running')

    def test_services(self):
        rows = [{'Names': 'app-redis-1', 'State': 'running', 'Status': 'Up (healthy)', 'Image': 'redis:7'},
                {'Names': 'app-redis-2', 'State': 'running', 'Status': 'Up (unhealthy)', 'Image': 'redis:7'},
                {'Names': 'app-postgres-1', 'State': 'exited', 'Status': 'Exited', 'Image': 'postgres:18'}]
        states = service_states(rows, [('Redis',['redis']), ('PostgreSQL',['postgres']), ('Qdrant',['qdrant'])])
        self.assertEqual([r[1] for r in states], ['PARTIAL 1/2', 'NOT READY 0/1', 'NOT FOUND'])
        self.assertEqual(service_states(None, [('Redis',['redis'])])[0][1], 'UNKNOWN')

    def test_http_records_status_and_latency_and_handles_timeout(self):
        endpoint = parse_args(['--http-check', 'Gitea=http://localhost:3000/health?full=1']).http_checks['Gitea']
        response = SimpleNamespace(status=503)
        with patch('dashboard.HTTPConnection') as connection:
            client = connection.return_value
            client.getresponse.return_value.__enter__.return_value = response
            result = http_check(endpoint)
            connection.assert_called_once_with('localhost', 3000, timeout=3)
            client.request.assert_called_once_with('GET', '/health?full=1', headers={'Connection': 'close'})
            client.close.assert_called_once()
            self.assertEqual(result.status, 503)
            self.assertGreaterEqual(result.elapsed_ms, 0)
            self.assertEqual(http_state(result)[0], f'503 {result.elapsed_ms} ms')

            client.getresponse.side_effect = TimeoutError
            failed = http_check(endpoint)
            self.assertIsNone(failed.status)
            self.assertTrue(http_state(failed)[0].startswith('TIMEOUT '))

    def test_rejects_invalid_checks_and_thresholds(self):
        for argv in (
            ['--http-check', 'Broken=file:///tmp/status'],
            ['--http-check', 'Broken=http://localhost:65536/'],
            ['--http-check', 'Broken=https://user@localhost/'],
            ['--http-check', 'Web=http://localhost/', '--http-check', 'Web=http://localhost/health'],
            ['--disk-warn', '101'],
            ['--cpu-warn', 'nan'],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(argv)

    def test_history_and_alerts_follow_current_readings(self):
        args = parse_args(['--disk-warn', '90', '--cpu-warn', '80', '--gpu-warn', '82', '--ascii'])
        hot_disk = SimpleNamespace(percent=90, used=90, total=100)
        cooler_disk = SimpleNamespace(percent=80, used=80, total=100)
        with patch('dashboard.hardware_temperatures', return_value=(80, {'AMD': 82, 'Intel': 83})), \
                patch('dashboard.psutil.disk_usage', return_value=hot_disk):
            app = Dashboard(args)
        gpu = {'name': 'NVIDIA test', 'usage': 12, 'used': 350, 'total': 8192, 'temp': 82, 'power': 10}
        app.accept_gpu((gpu, None))
        rendered = render_snapshot(app, 80, 24)
        self.assertIn('DISK ALERT 90%', rendered)
        self.assertIn('TEMP 80.0 C HOT', rendered)
        self.assertIn('GPU TEMP AMD 82.0 C HOT', rendered)
        self.assertIn('GPU TEMP Intel 83.0 C HOT', rendered)
        self.assertIn('TEMP 82.0 C HOT', rendered)

        with patch('dashboard.hardware_temperatures', return_value=(65, {'AMD': 75})), \
                patch('dashboard.psutil.disk_usage', return_value=cooler_disk):
            app.sample_local()
        app.accept_gpu(({**gpu, 'temp': 74}, None))
        rendered = render_snapshot(app, 80, 24)
        self.assertNotIn('DISK ALERT', rendered)
        self.assertNotIn(' HOT', rendered)
        self.assertIn('TEMP 65.0 C | MAX 80.0 C', rendered)
        self.assertIn('GPU TEMP Intel N/A | MAX 83.0 C', rendered)
        self.assertIn('MAX 82.0 C', rendered)
        self.assertEqual(list(app.temp_history['Intel']), [83, None])

    def test_http_rows_show_results_with_docker_status(self):
        args = parse_args(['--service', 'Gitea=gitea', '--http-check', 'Gitea=https://gitea.example.com', '--ascii'])
        app = Dashboard(args)
        self.assertIn('WAITING', render_snapshot(app, 80, 24))
        app.accept_docker(([{'Names': 'gitea', 'State': 'running'}], None))
        app.accept_http('Gitea', HttpResult(503, 25))
        rendered = render_snapshot(app, 80, 24)
        self.assertIn('HTTP Gitea', rendered)
        self.assertIn('503 25 ms', rendered)
        self.assertIn('UP 1/1', rendered)
        self.assertIn('CHECK HTTP ENDPOINTS', rendered)

    def test_render(self):
        args = SimpleNamespace(title='ISAI', interface=None, disk='/', ascii=False,
            services=[(s.split('=')[0], s.split('=')[1].split(',')) for s in DEFAULT_SERVICES])
        with patch('dashboard.hardware_temperatures', return_value=(53, {})):
            app = Dashboard(args)
        gpu = {'name':'RTX 3070 Laptop GPU','usage':12.,'used':350.,'total':8192.,'temp':37.,'power':10.2}
        app.accept_gpu((gpu, None))
        app.gpu_history.extend([0, 12, 22, 50, 10, 15])
        app.rows = [{'Names':a[0], 'Image':a[0], 'State':'running','Status':'Up (healthy)'} for _,a in args.services]
        app.docker_error = None
        app.rx_history.extend([0, 200, 500, 300]); app.tx_history.extend([100, 500, 100, 300])
        for width,height in [(80,24),(120,36),(160,45)]:
            rendered = render_snapshot(app, width, height)
            self.assertIn('RTX 3070', rendered)
            self.assertIn('TEMP 53.0 °C', rendered)
            self.assertIn('TEMP 37.0 °C', rendered)
            self.assertIn('WATCHED CONTAINERS UP', rendered)
            self.assertEqual(len(rendered.splitlines()),height)

    def test_gpu_panel_visibility_and_compact_temperatures(self):
        args = SimpleNamespace(title='ISAI', interface=None, disk='/', ascii=True, services=[])
        with patch('dashboard.hardware_temperatures', return_value=(53, {'AMD': 41})):
            app = Dashboard(args)

        with patch('dashboard.nvidia_present', return_value=False):
            app.accept_gpu((None, 'No device'))
        rendered = render_snapshot(app, 80, 24)
        self.assertNotIn('GPU ENGINE', rendered)
        self.assertNotIn('NVIDIA unavailable', rendered)
        self.assertNotIn('| GPU  ', rendered)
        self.assertIn('TEMP 53.0 C', rendered)
        self.assertIn('GPU TEMP AMD 41.0 C', rendered)
        self.assertNotIn('°', rendered)

        with patch('dashboard.nvidia_present', return_value=True):
            app.accept_gpu((None, 'Driver not loaded'))
        app.cpu_temp = None
        rendered = render_snapshot(app, 80, 24)
        self.assertIn('GPU ENGINE', rendered)
        self.assertIn('NVIDIA unavailable', rendered)
        self.assertIn('Driver not loaded', rendered)
        self.assertIn('TEMP N/A', rendered)


if __name__ == '__main__':
    unittest.main()
