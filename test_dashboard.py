import io
import json
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from rich.console import Console
from dashboard import (
    DEFAULT_SERVICES, Dashboard, HttpResult, docker_info, gpu_info, hardware_temperatures,
    http_check, http_state, nvidia_present, parse_args, service_states,
)
from monitoring import container_list, traefik_info


def render_snapshot(app, width, height):
    stream = io.StringIO()
    console = Console(file=stream, width=width, height=height, color_system=None)
    console.print(app.render(width, height))
    return stream.getvalue()


def access_record(timestamp, status, path="/health", elapsed_ms=25):
    return json.dumps({
        "StartUTC": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
        "Duration": elapsed_ms * 1_000_000, "RequestHost": "app.example.test",
        "RequestMethod": "GET", "RequestPath": path, "DownstreamStatus": status,
    })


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
        self.assertIn('CONTAINERS & SERVICES', rendered)
        check = next(line for line in rendered.splitlines() if '503 25 ms' in line)
        self.assertIn('HTTP', check)
        self.assertIn('Gitea', check)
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
        self.assertIn('TRAEFIK REQUESTS', rendered)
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
        self.assertNotIn('GPU ENGINE', rendered)
        self.assertIn('GPU TEMP N/A', rendered)
        self.assertIn('NVIDIA unavailable', rendered)
        self.assertIn('Driver not loaded', rendered)
        self.assertIn('TEMP N/A', rendered)

    def test_traefik_summary_and_recent_requests(self):
        now = 1_800_000_000
        with TemporaryDirectory() as directory:
            log = Path(directory) / 'access.log'
            self.assertEqual(traefik_info(log, now).issue, 'Access log not found')
            log.write_text('\n'.join([
                access_record(now - 90, 503),
                access_record(now - 70, 200, '/slow', elapsed_ms=20_000),
                access_record(now - 20, 404, '/missing'),
                access_record(now - 10, 503, '/health\x1b[31m?token=secret'),
                '{"incomplete":',
            ]))
            snapshot = traefik_info(log, now)
            self.assertEqual((snapshot.requests, snapshot.errors), (3, 1))
            self.assertEqual(snapshot.recent[0].path, '/health?[31m')
            self.assertEqual(snapshot.recent[0].elapsed_ms, 25)

            # Re-read the current path after rotation or truncation.
            log.write_text(access_record(now - 3, 204) + '\n')
            snapshot = traefik_info(log, now)
            self.assertEqual((snapshot.requests, snapshot.errors), (1, 0))

    def test_traefik_tail_reports_partial_window(self):
        now = 1_800_000_000
        latest = access_record(now - 2, 500) + '\n'
        with TemporaryDirectory() as directory:
            log = Path(directory) / 'access.log'
            log.write_text(access_record(now - 12, 200) + '\n' + latest)
            with patch('monitoring.TRAEFIK_TAIL_BYTES', len(latest) + 12):
                snapshot = traefik_info(log, now)
        self.assertTrue(snapshot.partial)
        self.assertEqual((snapshot.requests, snapshot.errors), (1, 1))

    def test_container_list_groups_by_project_and_joins_stats_by_id(self):
        rows = [
            {'ID': '000000000001', 'Names': 'sg-web-1', 'State': 'running', 'Status': 'Up (healthy)',
             'Labels': 'com.docker.compose.project=sg,com.docker.compose.service=web'},
            {'ID': '000000000002', 'Names': 'sg-worker-1', 'State': 'running', 'HealthStatus': 'unhealthy',
             'Labels': 'com.docker.compose.project=sg,com.docker.compose.service=worker'},
            {'ID': '000000000003', 'Names': 'store_db.1.example', 'State': 'exited', 'Status': 'Exited (0)',
             'HealthStatus': 'unhealthy', 'Labels': 'com.docker.stack.namespace=store'},
        ]
        stats = [
            {'ID': '000000000002abc', 'CPUPerc': '8.00%', 'MemUsage': '40MiB / 2GiB', 'NetIO': '1MB / 2MB'},
            {'ID': '000000000003', 'CPUPerc': '1.00%'},
        ]
        worker, web, db = container_list(rows, stats)
        self.assertEqual((worker.project, worker.name, worker.status), ('sg', 'worker-1', 'UNHEALTHY'))
        self.assertEqual((worker.cpu, worker.memory, worker.rx, worker.tx), ('8.00%', '40MiB', '1MB', '2MB'))
        self.assertEqual(web.status, 'HEALTHY')
        self.assertEqual((db.project, db.status, db.cpu), ('store', 'STOPPED', '-'))

    def test_panel_lists_scroll_independently_on_one_screen(self):
        app = Dashboard(parse_args(['--ascii', '--service', 'SG=unit']))
        app.accept_docker(([{'ID': str(i), 'Names': f'unit-{i:02d}', 'State': 'running'} for i in range(30)], None))
        app.accept_stats(([], None))
        now = 1_800_000_000
        with TemporaryDirectory() as directory:
            log = Path(directory) / 'access.log'
            entries = [access_record(now - 9 + i, 503 if i == 5 else 200, f'/route-{i}?token=private') for i in range(6)]
            log.write_text('\n'.join(entries) + '\n')
            app.accept_traffic(traefik_info(log, now))

        rendered = render_snapshot(app, 80, 24)
        for expected in ('SYSTEM TELEMETRY', 'TRAEFIK REQUESTS', 'CONTAINERS & SERVICES',
                         '6 req  1 5xx', '30 containers', 'UP 30/30', '503  GET /route-5',
                         '1-3/31 rows', '1-3/6 shown', 'unit-00'):
            self.assertIn(expected, rendered)
        self.assertNotIn('private', rendered)
        self.assertEqual(len(rendered.splitlines()), 24)

        app.handle_key(ord('j'))
        rendered = render_snapshot(app, 80, 24)
        self.assertIn('2-4/31 rows', rendered)
        self.assertIn('1-3/6 shown', rendered)
        app.handle_key(ord('n'))
        rendered = render_snapshot(app, 80, 24)
        self.assertIn('2-4/31 rows', rendered)
        self.assertIn('2-4/6 shown', rendered)
        self.assertNotIn('/route-5', rendered)
        app.handle_key(ord('k'))
        app.handle_key(ord('p'))
        rendered = render_snapshot(app, 80, 24)
        self.assertIn('1-3/31 rows', rendered)
        self.assertIn('/route-5', rendered)


if __name__ == '__main__':
    unittest.main()
