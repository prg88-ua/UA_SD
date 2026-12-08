// Uso: node tools/front_live_smoke.cjs [--watch-outage] [--revoke]
const assert = require('node:assert/strict');
const { createHash, X509Certificate } = require('node:crypto');
const { readFile, mkdir } = require('node:fs/promises');
const https = require('node:https');
const { join } = require('node:path');
const { chromium } = require('playwright');

const front = new URL(process.env.WM_FRONT_URL || 'https://localhost:5000');
const api = new URL(process.env.WM_PUBLIC_API_URL || 'https://localhost:5443');
const chromiumPath = process.env.WM_CHROME;
const screenshotDir = process.env.WM_FRONT_SCREENSHOTS;
const stationCount = Number(process.env.WM_FRONT_EXPECT_STATIONS || '2');
const activeCount = Number(process.env.WM_FRONT_EXPECT_ACTIVE || '0');
const watchOutage = process.argv.includes('--watch-outage');
const watchKey = process.argv.includes('--watch-key-error');
const revoke = process.argv.includes('--revoke');
const routes = new Set(['/api/stations', '/api/operators', '/api/irrigations', '/api/logs']);
const secrets = new Set(['token', 'token_digest', 'token_hash', 'credential', 'key', 'key_material',
    'secret', 'enrollment', 'enrollment_secret']);

function peerPin(url, ca) {
    // Comprobar la cadena y el nombre con la CA de ensayo antes de permitir
    // específicamente la clave pública de ese certificado en Chromium.
    return new Promise((resolve, reject) => {
        const request = https.get(url, { agent: false, ca, timeout: 5000 }, (response) => {
            try {
                const certificate = new X509Certificate(response.socket.getPeerCertificate().raw);
                const spki = certificate.publicKey.export({ type: 'spki', format: 'der' });
                resolve(createHash('sha256').update(spki).digest('base64'));
            } catch (error) {
                reject(error);
            } finally {
                response.resume();
            }
        });
        request.on('timeout', () => request.destroy(new Error('Timeout TLS en ' + url.origin)));
        request.on('error', reject);
    });
}

function assertPublicFields(value) {
    if (typeof value === 'string') {
        assert.ok(!/\bBearer\s+[a-z0-9._-]{20,}|-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----/i.test(value),
            'Material de autenticación en una respuesta pública');
    }
    if (value === null || typeof value !== 'object') return;
    for (const [field, entry] of Object.entries(value)) {
        assert.ok(!secrets.has(field.toLowerCase()), 'Campo de credencial expuesto: ' + field);
        assertPublicFields(entry);
    }
}

async function visible(page, selector, text, timeout = 20_000) {
    await page.locator(selector).filter({ hasText: text }).waitFor({ timeout });
}

async function capture(page, name) {
    if (!screenshotDir) return;
    await mkdir(screenshotDir, { recursive: true });
    await page.screenshot({ path: join(screenshotDir, name), fullPage: true });
    console.log('Captura Docker local: ' + name);
}

async function verifyLive(page) {
    const seen = new Map();
    const browserErrors = [];
    page.on('pageerror', (error) => browserErrors.push(error.message));
    page.on('response', (response) => {
        const url = new URL(response.url());
        if (url.origin === api.origin && response.ok() && !seen.has(url.pathname)) {
            seen.set(url.pathname, response);
        }
    });
    let requestsWithAuth = 0;
    let nonReadCalls = 0;
    page.on('request', (request) => {
        if (new URL(request.url()).origin !== api.origin) return;
        if (request.headers().authorization) requestsWithAuth++;
        if (request.method() !== 'GET') nonReadCalls++;
    });

    const responsePromise = page.waitForResponse((response) =>
        response.url() === api.origin + '/api/stations' && response.ok(),
    );
    await page.goto(front.origin, { waitUntil: 'load' });
    assert.equal(new URL(page.url()).origin, front.origin);
    const stationResponse = await responsePromise;
    const stations = await stationResponse.json();
    assert.ok(Array.isArray(stations), 'Respuesta de estaciones inválida');
    assert.ok(stations.length >= stationCount, 'Estaciones que faltan en la API: ' + stations.length);
    const active = stations.filter((station) => station.registered && station.active && station.token_valid);
    assert.ok(active.length >= activeCount, 'Estaciones activas que faltan en la API: ' + active.length);
    await visible(page, '#api-status', 'API_Central en directo');
    await visible(page, '#logs-status', 'En directo');
    for (const station of stations) {
        const row = page.locator('#stations-table-body tr').filter({ hasText: station.id });
        await row.waitFor();
        if (station.registered) assert.match(await row.innerText(), /Registrada/);
    }
    for (const path of routes) {
        assert.ok(seen.has(path), 'El navegador no leyó ' + path);
        assertPublicFields(await seen.get(path).json());
    }
    assert.equal(await page.getByRole('button', { name: 'Revocar clave' }).count(), 0);
    assert.equal(requestsWithAuth, 0);
    assert.equal(nonReadCalls, 0);
    assert.deepEqual(browserErrors, []);
    return stations.map((station) => station.id).sort();
}

async function revokeFromPanel(pages) {
    for (const url of [front, api]) {
        assert.ok(['localhost', '127.0.0.1'].includes(url.hostname), 'Usa únicamente el simulacro local');
    }
    const token = (await readFile(process.env.WM_SMOKE_ADMIN_FILE, 'utf8')).trim();
    const [admin, reader] = pages;
    await admin.locator('#admin-access summary').click();
    await admin.locator('#admin-password').fill(token);
    await admin.getByRole('button', { name: 'Habilitar controles' }).click();
    admin.once('dialog', (dialog) => dialog.accept());
    const row = admin.locator('#stations-table-body tr').filter({ hasText: 'WS-01' });
    const revoked = admin.waitForResponse((response) =>
        response.url() === api.origin + '/api/stations/WS-01/revoke'
        && response.request().method() === 'POST' && response.ok(),
    );
    await row.getByRole('button', { name: 'Revocar clave' }).click();
    await revoked;
    await admin.getByRole('button', { name: 'Cerrar administración' }).click();
    await Promise.all(pages.map((page) => visible(page, '#stations-table-body tr', 'Clave revocada')));
    const second = reader.locator('#stations-table-body tr').filter({ hasText: 'WS-02' });
    assert.match(await second.innerText(), /Disponible/);
    await capture(reader, 'panel-docker-clave-revocada.png');
    console.log('Revocación real desde el panel, visible en ambas sesiones; WS-02 disponible.');
}

async function main() {
    assert.equal(front.protocol, 'https:');
    assert.equal(api.protocol, 'https:');
    assert.ok(Number.isInteger(stationCount) && stationCount >= 0);
    assert.ok(Number.isInteger(activeCount) && activeCount >= 0);
    const caPath = process.env.WM_SMOKE_CA_FILE;
    const args = [];
    if (caPath) {
        const ca = await readFile(caPath);
        const pins = await Promise.all([peerPin(front, ca), peerPin(api, ca)]);
        args.push('--ignore-certificate-errors-spki-list=' + pins.join(','));
        console.log('Certificados de Front y API verificados con la CA y su nombre HTTPS.');
    }
    const browser = await chromium.launch({ executablePath: chromiumPath, args, headless: true });
    try {
        const pages = await Promise.all([browser.newPage(), browser.newPage()]);
        assert.notEqual(pages[0].context(), pages[1].context());
        await pages[0].setViewportSize({ width: 1440, height: 980 });
        await pages[1].setViewportSize({ width: 1280, height: 900 });
        const [first, second] = await Promise.all(pages.map(verifyLive));
        assert.deepEqual(first, second, 'El catálogo difiere entre sesiones');
        console.log('Dos contextos HTTPS independientes: ' + first.join(', '));
        if (revoke) {
            await revokeFromPanel(pages);
        } else if (!watchKey) {
            await capture(pages[0], 'panel-docker-sesion-a.png');
            await capture(pages[1], 'panel-docker-sesion-b.png');
        }
        if (watchOutage) {
            console.log('FRONT_SMOKE_LISTO_PARA_CAIDA_API');
            await Promise.all(pages.map((page) => visible(page, '#api-status', 'Datos antiguos', 60_000)));
            for (const [index, page] of pages.entries()) {
                for (const id of first) await visible(page, '#stations-table-body', id, 3_000);
                await capture(page, 'panel-docker-api-caida-' + (index + 1) + '.png');
            }
            console.log('FRONT_SMOKE_LISTO_PARA_RESTAURAR_API');
            await Promise.all(pages.map((page) => visible(page, '#api-status', 'recuperada', 60_000)));
            await Promise.all(pages.map((page) => visible(page, '#logs-status', 'En directo')));
            await capture(pages[0], 'panel-docker-api-recuperada.png');
            console.log('Ambas sesiones conservaron los datos históricos y se recuperaron.');
        }
        if (watchKey) {
            console.log('FRONT_SMOKE_LISTO_PARA_FALLO_CLAVE');
            await Promise.all(pages.map((page) =>
                visible(page, '#stations-table-body tr', 'CLAVE_ENGINE_INCORRECTA', 45_000),
            ));
            await capture(pages[0], 'panel-docker-clave-incompatible.png');
            await Promise.all(pages.map((page) => page.locator('#stations-table-body tr')
                .filter({ hasText: 'CLAVE_ENGINE_INCORRECTA' }).waitFor({ state: 'hidden', timeout: 45_000 }),
            ));
            console.log('Fallo de clave y recuperación observados en dos sesiones.');
        }
    } finally {
        await browser.close();
    }
}

main().catch((error) => {
    console.error(error);
    process.exitCode = 1;
});
