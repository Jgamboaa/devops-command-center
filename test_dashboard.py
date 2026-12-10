import io
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from rich.console import Console
from dashboard import Dashboard, DEFAULT_SERVICES, service_states, gpu_info, docker_info, Graph


class DashboardTests(unittest.TestCase):
    def test_gpu_csv(self):
        with patch('dashboard.cmd', return_value=('NVIDIA GeForce RTX 3070 Laptop GPU, 12, 350, 8192, 37, 10.2\n', None)):
            gpu, error = gpu_info(0)
        self.assertIsNone(error)
        self.assertEqual(gpu['total'], 8192)
        self.assertEqual(gpu['power'], 10.2)

    def test_gpu_missing(self):
        with patch('dashboard.cmd', return_value=('', 'No device')):
            self.assertEqual(gpu_info(0), (None, 'No device'))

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

    def test_render(self):
        args = SimpleNamespace(title='ISAI', interface=None, disk='/', ascii=False,
            services=[(s.split('=')[0], s.split('=')[1].split(',')) for s in DEFAULT_SERVICES])
        app = Dashboard(args)
        app.gpu = {'name':'RTX 3070 Laptop GPU','usage':12.,'used':350.,'total':8192.,'temp':37.,'power':10.2}
        app.gpu_history.extend([0, 12, 22, 50, 10, 15])
        app.rows = [{'Names':a[0], 'Image':a[0], 'State':'running','Status':'Up (healthy)'} for _,a in args.services]
        app.docker_error = None
        app.rx_history.extend([0, 200, 500, 300]); app.tx_history.extend([100, 500, 100, 300])
        for width,height in [(80,24),(120,36),(160,45)]:
            stream = io.StringIO()
            c = Console(file=stream, width=width, height=height, color_system=None)
            c.print(app.render(width,height))
            rendered = stream.getvalue()
            self.assertIn('RTX 3070', rendered)
            self.assertIn('WATCHED CONTAINERS UP', rendered)
            self.assertEqual(len(rendered.splitlines()),height)


if __name__ == '__main__':
    unittest.main()
