"""Contrato estático del Front y prueba optativa en dos sesiones de Chromium."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import urlopen

from WM_Dashboard.__main__ import api_origin, front_handler


@contextmanager
def serve_front(api_url):
    with ThreadingHTTPServer(("127.0.0.1", 0), front_handler(api_url)) as server:
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            runner.join(5)


class FrontContractTests(unittest.TestCase):
    def test_origin_does_not_accept_credentials_or_routes(self):
        self.assertEqual(api_origin("https://127.0.0.1:5050/"), "https://127.0.0.1:5050")
        for value in ("https://user:password@localhost", "https://localhost/api",
                      "https://localhost/?key=secret", "javascript:alert(1)"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                api_origin(value)

    def test_front_exposes_public_config_and_assets_only(self):
        with serve_front("https://localhost:5043") as base:
            with urlopen(base + "/config.js", timeout=3) as response:
                self.assertEqual(response.headers["Cache-Control"], "no-store")
                self.assertIn("connect-src https://localhost:5043",
                              response.headers["Content-Security-Policy"])
                self.assertEqual(response.read(),
                                 b'window.WM_PUBLIC_API_URL = "https://localhost:5043";\n')
            for resource in ("/", "/index.html", "/dashboard.css", "/dashboard.js"):
                with self.subTest(resource=resource), urlopen(base + resource, timeout=3) as response:
                    self.assertEqual(response.status, 200)
            for path in ("/api/stations", "/.env", "/__main__.py"):
                with self.subTest(path=path), self.assertRaises(HTTPError) as caught:
                    urlopen(base + path, timeout=3)
                self.assertEqual(caught.exception.code, 404)


BROWSER = r"""
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { randomBytes } = require('node:crypto');
const { mkdir } = require('node:fs/promises');
const http = require('node:http');
const { once } = require('node:events');
const { join } = require('node:path');
const { chromium } = require('playwright');

const [python, browserPath, captureDir] = process.argv.slice(1);
const token = randomBytes(32).toString('hex');
let stage = 0;
let revocations = 0;
const now = Date.now() / 1000;

function stations() {
    return [{
        id: 'WS-01', location: 'Parque Central', registered: true, active: revocations === 0,
        token_valid: true, token_expires_at: now + 3600, key_version: 2, revoked: revocations === 1,
        status: revocations ? 'OUT_OF_SERVICE' : 'WATERING', current_operator: 'FO-01',
        current_flow: revocations ? 0 : 15, accumulated_volume: 0.5, last_health_check: now,
        weather: { city: 'Alicante', source: 'simulated', temperature: -1, rain: false, alert: true,
            observed_at: now, sampled_at: now, stale: false },
    }, {
        id: 'WS-02', location: 'Jardín <b>Norte</b>', registered: true, active: true,
        token_valid: true, token_expires_at: now + 3600, key_version: 1, status: 'AVAILABLE',
        current_flow: 0, accumulated_volume: stage ? 1 : 0,
        weather: { city: 'Valencia', source: 'simulated', temperature: 12, rain: false,
            observed_at: now, sampled_at: now, error: stage ? 'HTTP_429' : null,
            stale: Boolean(stage) },
    }];
}

const api = http.createServer((request, response) => {
    const headers = {
        'Access-Control-Allow-Origin': request.headers.origin ?? '*',
        'Access-Control-Allow-Headers': 'Authorization, Content-Type',
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
        'Content-Type': 'application/json',
    };
    const send = (status, body) => {
        response.writeHead(status, headers);
        response.end(JSON.stringify(body));
    };
    const route = request.url.split('?')[0];
    if (request.method === 'OPTIONS') return send(204, null);
    if (request.method === 'POST' && route === '/api/stations/WS-01/revoke') {
        if (request.headers.authorization !== 'Bearer ' + token) return send(401, {});
        revocations++;
        return send(200, { ok: true });
    }
    const result = {
        '/api/stations': stations(),
        '/api/operators': [{ id: 'FO-01', name: 'Operario 1' }, { id: 'FO-02', name: 'Operario 2' }],
        '/api/irrigations': revocations ? [] : [
            { id: 'ensayo-front-01', ws: 'WS-01', operator: 'FO-01', volume: 0.5, started: true },
        ],
        '/api/logs': {
            entries: request.url.includes('after=0') ? [{
                id: 1, time: '2026-11-30T12:00:00+00:00', level: 'INFO', message: 'Sesión activada en API simulada de la prueba de Front',
                actor: 'WS-01', action: 'autenticación', result: 'OK', origin: '127.0.0.1',
            }] : [],
            last_id: 1, session: 'front-demo', reset: false, truncated: false,
        },
    };
    return route in result ? send(200, result[route]) : send(404, {});
});

async function listen(port = 0) {
    await new Promise((resolve, reject) => {
        api.once('error', reject);
        api.listen(port, '127.0.0.1', () => {
            api.removeListener('error', reject);
            resolve();
        });
    });
    return api.address().port;
}

async function stopFixture() {
    await new Promise((resolve, reject) => {
        api.close((error) => error ? reject(error) : resolve());
        api.closeAllConnections();
    });
}

async function checkText(page, selector, text) {
    const matches = page.locator(selector).filter({ hasText: text });
    await matches.waitFor({ timeout: 8000 });
}

async function main() {
    const apiPort = await listen();
    const apiOrigin = 'http://127.0.0.1:' + apiPort;
    const front = spawn(python, ['-B', '-m', 'WM_Dashboard', '--bind', '127.0.0.1', '--port', '0',
        '--api-url', apiOrigin], { stdio: ['ignore', 'pipe', 'ignore'] });
    let browser;
    try {
        const ready = await Promise.race([
            once(front.stdout, 'data'),
            once(front, 'exit').then(([code]) => { throw new Error('Front terminó: ' + code); }),
        ]);
        const port = String(ready[0]).match(/Puerto (\d+)/)[1];
        const frontURL = 'http://127.0.0.1:' + port;
        browser = await chromium.launch({ executablePath: browserPath, headless: true });
        const pages = await Promise.all([browser.newPage(), browser.newPage()]);
        for (const page of pages) await page.setViewportSize({ width: 1440, height: 980 });
        assert.notEqual(pages[0].context(), pages[1].context());
        await Promise.all(pages.map(async (page) => {
            await page.goto(frontURL);
            await checkText(page, '#stations-table-body', 'WS-02');
            await checkText(page, '#stations-table-body', 'Simulado');
            await checkText(page, '#stations-table-body', 'Jardín <b>Norte</b>');
            await checkText(page, '#stations-table-body', 'Token vigente');
            await checkText(page, '#stations-table-body', 'Alerta meteorológica activa');
            await checkText(page, '#operators', 'FO-02');
            await checkText(page, '#irrigations', 'ensayo-front-01');
            await checkText(page, '#logs-output', '127.0.0.1');
            assert.equal(await page.getByRole('button', { name: 'Revocar clave' }).count(), 0);
            assert.ok(!(await page.content()).includes(token));
        }));
        if (captureDir) {
            await mkdir(captureDir, { recursive: true });
            await pages[0].screenshot({ path: join(captureDir, 'panel-contrato-simulado.png'), fullPage: true });
        }
        await stopFixture();
        await Promise.all(pages.map(async (page) => {
            await checkText(page, '#api-status', 'Datos antiguos');
            await checkText(page, '#stations-table-body', 'WS-02');
        }));
        if (captureDir) {
            await pages[1].screenshot({ path: join(captureDir, 'panel-contrato-api-caida.png'), fullPage: true });
        }
        stage = 1;
        await listen(apiPort);
        await Promise.all(pages.map(async (page) => {
            await checkText(page, '#api-status', 'recuperada');
            await checkText(page, '#stations-table-body', 'HTTP_429');
            await checkText(page, '#stations-table-body', 'Clima sin actualizar');
        }));
        const unauthorized = await fetch(apiOrigin + '/api/stations/WS-01/revoke', { method: 'POST' });
        assert.equal(unauthorized.status, 401);
        assert.equal(revocations, 0);
        const [admin, publicView] = pages;
        await admin.getByText('Administración', { exact: true }).click();
        await admin.getByLabel('Credencial de administración').fill(token);
        await admin.getByRole('button', { name: 'Habilitar controles' }).click();
        assert.equal(await admin.locator('#admin-password').inputValue(), '');
        admin.once('dialog', (dialog) => dialog.accept());
        await admin.getByRole('row').filter({ hasText: 'WS-01' })
            .getByRole('button', { name: 'Revocar clave' }).click();
        await checkText(publicView, '#stations-table-body', 'Clave revocada');
        assert.equal(await publicView.getByRole('button', { name: 'Revocar clave' }).count(), 0);
        assert.equal(revocations, 1);
        assert.ok(!(await admin.content()).includes(token));
        await admin.getByRole('button', { name: 'Cerrar administración' }).click();
        assert.equal(await admin.getByRole('button', { name: 'Revocar clave' }).count(), 0);
        if (captureDir) {
            await publicView.screenshot({ path: join(captureDir, 'panel-contrato-recuperado.png'), fullPage: true });
        }
        console.log('2 sesiones aisladas: lectura, caída TCP, recuperación y acción protegida del contrato simulado.');
    } finally {
        if (browser) await browser.close();
        front.kill();
        if (api.listening) await stopFixture();
    }
}

main().catch((error) => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(os.getenv("WM_FRONT_BROWSER_TEST") == "1",
                     "Configura WM_FRONT_BROWSER_TEST=1, Node, Playwright y Chromium")
class FrontBrowserTests(unittest.TestCase):
    def test_two_views_keep_old_data_and_recover(self):
        node = shutil.which("node")
        self.assertIsNotNone(node)
        browser = os.environ.get("WM_CHROME", r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        self.assertTrue(Path(browser).is_file(), "Indica el ejecutable de Chromium en WM_CHROME")
        env = os.environ.copy()
        env.setdefault("NODE_PATH", str(Path(node).resolve().parent.parent / "node_modules"))
        capture_dir = env.get("WM_FRONT_SCREENSHOTS", "")
        result = subprocess.run(
            [node, "-e", BROWSER, sys.executable, browser, capture_dir],
            env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True,
            text=True, encoding="utf-8", timeout=60, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
