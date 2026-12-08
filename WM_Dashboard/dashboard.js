(() => {
    'use strict';

    const apiOrigin = new URL(window.WM_PUBLIC_API_URL);
    const trustedAdminTransport = (
        apiOrigin.protocol === 'https:' && location.protocol === 'https:'
    ) || (
        ['localhost', '127.0.0.1', '[::1]'].includes(apiOrigin.hostname)
        && ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)
    );
    const statuses = new Map([
        ['AVAILABLE', ['Disponible', 'Disponibles', 'available']],
        ['WATERING', ['Regando', 'Regando', 'watering']],
        ['LEAK', ['Avería o fuga', 'Averías', 'leak']],
        ['OUT_OF_SERVICE', ['Fuera de servicio', 'Fuera de servicio', 'out-of-service']],
        ['OFFLINE', ['Desconectada', 'Desconectadas', 'offline']],
    ]);
    const $ = (id) => document.getElementById(id);
    const timeFormat = new Intl.DateTimeFormat('es-ES', { dateStyle: 'short', timeStyle: 'medium' });
    const numberFormat = new Intl.NumberFormat('es-ES', { maximumFractionDigits: 2 });
    let adminToken = '';
    let stations = null;
    let figures = '';
    let lastReading = null;
    let apiOnline = false;
    let reading = false;
    let sending = false;

    function el(tag, text = '', className = '') {
        // Los valores de catálogo, clima y auditoría se muestran siempre como texto.
        const element = document.createElement(tag);
        element.textContent = text;
        element.className = className;
        return element;
    }

    function timestamp(value) {
        if (value === null || value === undefined || value === '') return '';
        const date = new Date(typeof value === 'number' ? value * 1000 : value);
        return Number.isNaN(date.getTime()) ? '' : timeFormat.format(date);
    }

    function measurement(value, unit) {
        return typeof value === 'number' && Number.isFinite(value)
            ? numberFormat.format(value) + ' ' + unit
            : '—';
    }

    function notice(id, text, kind) {
        const node = $(id);
        node.classList.add('notice');
        node.dataset.kind = kind;
        if (node.textContent !== text) node.textContent = text;
    }

    async function readAPI(path, options = {}) {
        // Solo API_Central recibe estas peticiones. Un fallo de CORS o de red
        // conserva la última vista y un redirect jamás reenvía la credencial.
        const response = await fetch(new URL(path, apiOrigin), {
            cache: 'no-store',
            credentials: 'omit',
            redirect: 'error',
            signal: AbortSignal.timeout(3500),
            ...options,
        });
        if (!response.ok) {
            const error = new Error('HTTP ' + response.status);
            error.status = response.status;
            throw error;
        }
        return response.json();
    }

    function stationActionButton(ws, action, label, colour) {
        const button = el('button', label, colour);
        button.type = 'button';
        button.dataset.station = ws.id;
        button.dataset.action = action;
        button.disabled = !apiOnline || sending;
        button.addEventListener('click', () => stationAction(ws.id, action));
        return button;
    }

    function weatherCell(weather) {
        const cell = el('td');
        if (!weather || !weather.city) {
            cell.append(el('span', 'Ciudad sin configurar', 'muted'));
            return cell;
        }
        const source = weather.source === 'simulated' ? 'Simulado'
            : weather.source === 'openweather' ? 'OpenWeather' : '';
        const observed = timestamp(weather.observed_at);
        const sampled = timestamp(weather.sampled_at);
        cell.append(el('strong', weather.city));
        if (source) cell.append(el('small', source, 'meta'));
        if (typeof weather.temperature === 'number') {
            cell.append(el('span', measurement(weather.temperature, '°C')
                + (weather.rain ? ' · Lluvia' : ' · Sin lluvia'), 'meta'));
        }
        if (weather.alert) cell.append(el('span', 'Alerta meteorológica activa', 'meta warning'));
        if (observed) {
            if (weather.observed_city && weather.observed_city !== weather.city) {
                cell.append(el('small', 'Dato anterior de ' + weather.observed_city, 'meta warning'));
            }
            cell.append(el('small', 'Último dato válido: ' + observed, 'meta'));
        }
        if (sampled) cell.append(el('small', 'Último intento: ' + sampled, 'meta'));
        if (weather.stale) {
            cell.append(el('small', 'Clima sin actualizar: WM_W no envía datos recientes', 'meta warning'));
        }
        // Central redacta el texto (igual que en su terminal) y conserva el
        // código entre paréntesis; si faltara, se muestra el código en una frase.
        if (weather.error) {
            cell.append(el('small', weather.error_message
                || 'Imposible acceder al clima (' + weather.error + ').', 'problem'));
        }
        return cell;
    }

    function stationRow(ws) {
        const row = el('tr');
        const identity = el('td');
        identity.append(el('strong', ws.id, 'id'), el('span', ws.location || '—', 'meta'));

        const state = el('td');
        const [label, , colour] = statuses.get(ws.status) || statuses.get('OFFLINE');
        state.append(el('span', label, 'badge ' + colour));
        // Guía: «Imposible conectar con WS X. Mensajes no comprensibles.» El
        // motivo del estado (clima, bloqueo, clave revocada...) solo se muestra
        // si no hay ya un error de cifrado que lo explique.
        if (ws.security_error) {
            state.append(el('small', ws.security_message || 'Imposible conectar con ' + ws.id
                + '. Mensajes no comprensibles (' + ws.security_error + ').', 'problem'));
        } else if (ws.status_detail) {
            state.append(el('small', ws.status_detail.charAt(0).toUpperCase() + ws.status_detail.slice(1),
                ws.status === 'OFFLINE' ? 'meta warning' : 'problem'));
        }
        const health = timestamp(ws.last_health_check);
        if (health) state.append(el('small', 'Último latido: ' + health, 'meta'));

        const registration = el('td');
        registration.append(
            el('span', ws.registered ? 'Registrada' : 'Sin registro', 'meta'),
            el('span', ws.active ? 'Sesión activa' : 'Sesión inactiva', 'meta'),
        );
        const expiry = timestamp(ws.token_expires_at);
        if (expiry) {
            const tokenState = ws.token_valid ? 'Token vigente hasta ' : 'Token sin vigencia · vencimiento ';
            registration.append(el('small', tokenState + expiry, ws.token_valid ? 'meta' : 'warning'));
        } else registration.append(el('small', 'Sin token vigente', 'muted'));
        if (ws.revoked) registration.append(el('small', 'Clave revocada', 'problem'));
        else if (ws.active && Number.isInteger(ws.key_version)) {
            registration.append(el('small', 'Versión de clave ' + ws.key_version, 'meta'));
        }
        // Activación (guía): una WS bloqueada desde Central sigue registrada.
        if (ws.blocked) registration.append(el('small', 'Desactivada desde Central', 'warning'));

        const measurements = el('td');
        measurements.append(
            el('strong', measurement(ws.accumulated_volume, 'L'), 'measure'),
            el('span', measurement(ws.current_flow, 'L/min'), 'meta measure'),
        );
        if (ws.current_operator) measurements.append(el('span', ws.current_operator, 'id'));

        row.append(identity, state, registration, weatherCell(ws.weather), measurements);
        if (adminToken) {
            const actions = el('td');
            const toolbar = el('div', '', 'toolbar');
            if (ws.status === 'AVAILABLE') toolbar.append(stationActionButton(ws, 'start', 'Regar', 'blue'));
            if (['WATERING', 'AVAILABLE'].includes(ws.status)) {
                const label = ws.status === 'WATERING' ? 'Parar y bloquear' : 'Bloquear';
                toolbar.append(stationActionButton(ws, 'block', label, 'orange'));
            }
            if (ws.status === 'OUT_OF_SERVICE') {
                toolbar.append(stationActionButton(ws, 'activate', 'Activar', 'green'));
            }
            if (ws.registered && !ws.revoked) {
                toolbar.append(stationActionButton(ws, 'revoke', 'Revocar clave', 'red'));
            }
            actions.append(toolbar);
            row.append(actions);
        }
        return row;
    }

    function renderStations() {
        if (stations === null) return;
        const table = $('stations-table-body');
        const focused = document.activeElement;
        const focusId = table.contains(focused) ? focused.dataset.station : null;
        const rows = stations.map(stationRow);
        if (!rows.length) {
            const row = el('tr');
            const cell = el('td', 'No hay estaciones en el catálogo.');
            cell.colSpan = adminToken ? 6 : 5;
            row.append(cell);
            rows.push(row);
        }
        table.replaceChildren(...rows);
        const count = new Map();
        for (const ws of stations) {
            const state = statuses.has(ws.status) ? ws.status : 'OFFLINE';
            count.set(state, (count.get(state) || 0) + 1);
        }
        const cards = [...statuses].map(([key, [, label, colour]]) => {
            const card = el('div', '', 'summary-card ' + colour);
            card.append(el('strong', count.get(key) || 0), el('span', label, 'meta'));
            return card;
        });
        $('summary-cards').replaceChildren(...cards);
        if (focusId) {
            [...table.querySelectorAll('button')].find((button) => (
                button.dataset.station === focusId && button.dataset.action === focused.dataset.action
            ))?.focus({ preventScroll: true });
        }
    }

    function showList(id, entries, toLabel, empty) {
        $(id).replaceChildren(...(entries.length ? entries.map((item) => el('li', toLabel(item)))
            : [el('li', empty, 'muted')]));
    }

    function syncAdmin() {
        $('global-actions').hidden = !adminToken;
        $('actions-heading').hidden = !adminToken;
        $('admin-clear').hidden = !adminToken;
        $('admin-form').hidden = Boolean(adminToken);
        document.querySelectorAll('[data-action]').forEach((button) => {
            button.disabled = !apiOnline || sending;
        });
    }

    async function refreshState() {
        if (reading) return;
        reading = true;
        try {
            const next = await Promise.all([
                readAPI('/api/stations'),
                readAPI('/api/operators'),
                readAPI('/api/irrigations'),
            ]);
            if (!next.every(Array.isArray)) throw new TypeError('Formato de lectura inesperado');
            const changed = JSON.stringify(next);
            if (!apiOnline) {
                const label = lastReading ? 'Conexión con API_Central recuperada' : 'API_Central en directo';
                notice('api-status', label, 'ok');
            }
            apiOnline = true;
            lastReading = Date.now() / 1000;
            if (changed !== figures) {
                const [nextStations, operators, irrigations] = next;
                stations = nextStations;
                renderStations();
                showList('operators', operators, (fo) => fo.id + (fo.name ? ' · ' + fo.name : ''),
                    'No hay operarios en el catálogo.');
                showList('irrigations', irrigations, (run) => (
                    [run.id || run.request_id, run.ws || run.ws_id, run.operator || run.operator_id,
                        measurement(run.volume ?? run.total_volume, 'L'),
                        run.started === false ? 'Pendiente de confirmación' : 'En curso'].filter(Boolean).join(' · ')
                ), 'No hay riegos en curso.');
                figures = changed;
            }
        } catch {
            apiOnline = false;
            // Sin ninguna lectura, la causa típica en la nube es que este
            // navegador aún no confía en el certificado propio de API_Central.
            const label = lastReading
                ? 'API_Central inaccesible · Datos antiguos de ' + timestamp(lastReading) + ' · Reintentando…'
                : 'API_Central inaccesible · Esperando la primera lectura… Si es la primera vez en este '
                    + 'navegador, abre ' + new URL('/health', apiOrigin) + ' y acepta su certificado.';
            notice('api-status', label, lastReading ? 'stale' : 'error');
        } finally {
            reading = false;
            syncAdmin();
        }
    }

    async function pollState() {
        await refreshState();
        // La siguiente lectura empieza al terminar la anterior, incluso si hay timeout.
        setTimeout(pollState, 1000);
    }

    function clearAdmin() {
        adminToken = '';
        $('admin-password').value = '';
        syncAdmin();
        renderStations();
    }

    $('admin-form').addEventListener('submit', (event) => {
        event.preventDefault();
        $('action-status').hidden = false;
        const input = $('admin-password');
        const value = input.value.trim();
        input.value = '';
        if (!trustedAdminTransport || !value) {
            notice('action-status', 'La administración requiere HTTPS en el Front y en API_Central.', 'error');
            return;
        }
        // La API valida cada orden. La clave vive en esta pestaña hasta salir o cerrar el modo.
        adminToken = value;
        notice('action-status', 'Controles habilitados en esta pestaña.', 'ok');
        syncAdmin();
        renderStations();
    });
    $('admin-clear').addEventListener('click', () => {
        clearAdmin();
        $('action-status').hidden = true;
    });
    window.addEventListener('pagehide', clearAdmin);

    async function stationAction(target, action) {
        if (!apiOnline || !adminToken || sending) return;
        let body = {};
        if (action === 'start') {
            const answer = prompt('Duración del riego en segundos:', '10');
            if (answer === null) return;
            const duration = Number(answer);
            if (!Number.isInteger(duration) || duration < 1 || duration > 3600) {
                $('action-status').hidden = false;
                notice('action-status', 'Introduce una duración entera de 1 a 3600 segundos.', 'error');
                return;
            }
            body = { duration };
        }
        if (action === 'revoke' && !confirm('¿Revocar la clave de ' + target + '?')) return;
        sending = true;
        syncAdmin();
        $('action-status').hidden = false;
        try {
            await readAPI('/api/stations/' + encodeURIComponent(target) + '/' + action, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    Authorization: 'Bearer ' + adminToken,
                },
                body: JSON.stringify(body),
            });
            notice('action-status', 'Orden recibida por Central para ' + target + '.', 'ok');
            await refreshState();
        } catch (error) {
            if ([401, 403].includes(error.status)) {
                clearAdmin();
                notice('action-status', 'API_Central ha rechazado la credencial.', 'error');
            } else {
                const label = error.status ? 'Orden rechazada (HTTP ' + error.status + ').'
                    : 'No se pudo confirmar la orden. Comprueba el estado antes de repetirla.';
                notice('action-status', label, 'error');
            }
        } finally {
            sending = false;
            syncAdmin();
        }
    }

    $('global-actions').addEventListener('click', (event) => {
        const button = event.target.closest('button[data-action]');
        if (button) stationAction('ALL', button.dataset.action);
    });

    const logsOutput = $('logs-output');
    let logsCursor = 0;
    let logsSession = '';
    let logsPaused = false;
    let logsVersion = 0;

    function appendLogEntry(entry) {
        const level = ['INFO', 'WARNING', 'ERROR'].includes(entry.level) ? entry.level : 'INFO';
        const line = el('div', '', 'log-' + level.toLowerCase());
        const context = [entry.actor, entry.origin, entry.action, entry.result]
            .filter((item) => typeof item === 'string' && item);
        const details = typeof entry.details === 'string' && entry.details !== entry.message
            ? entry.details : '';
        const parts = [entry.message, context.length ? '[' + context.join(' · ') + ']' : '', details];
        line.append(
            el('span', '[' + (entry.time || '—') + '] ', 'log-time'),
            el('span', level.padEnd(8), 'log-level'),
            el('span', parts.filter(Boolean).join(' '), 'log-message'),
        );
        logsOutput.append(line);
    }

    function trimLogsView() {
        while (logsOutput.childElementCount > 500) logsOutput.firstElementChild.remove();
        if ($('logs-follow').checked) logsOutput.scrollTop = logsOutput.scrollHeight;
    }

    $('logs-pause').addEventListener('click', () => {
        logsPaused = !logsPaused;
        logsVersion++;
        $('logs-pause').textContent = logsPaused ? 'Reanudar' : 'Pausar';
        $('logs-pause').setAttribute('aria-pressed', String(logsPaused));
        notice('logs-status', logsPaused ? 'En pausa' : 'Conectando…', '');
    });
    $('logs-clear').addEventListener('click', () => {
        logsOutput.replaceChildren(el('div', 'Vista limpia. Esperando nuevos eventos…', 'muted'));
    });
    $('logs-follow').addEventListener('change', trimLogsView);

    async function pollLogs() {
        const version = logsVersion;
        try {
            if (logsPaused) return;
            const params = new URLSearchParams({ after: String(logsCursor), session: logsSession });
            const result = await readAPI('/api/logs?' + params);
            if (version !== logsVersion) return;
            if (result.reset) {
                logsOutput.replaceChildren(el('div', 'Central ha abierto una nueva sesión de eventos.', 'muted'));
            }
            if (result.truncated) {
                logsOutput.append(el('div', 'Mostrando los últimos eventos disponibles.', 'muted'));
            }
            if (result.entries.length) {
                $('logs-empty')?.remove();
                result.entries.forEach(appendLogEntry);
            }
            logsCursor = result.last_id;
            logsSession = result.session;
            trimLogsView();
            notice('logs-status', 'En directo', 'ok');
        } catch {
            if (version === logsVersion) notice('logs-status', 'Sin conexión · Reintentando…', 'stale');
        } finally {
            setTimeout(pollLogs, 1000);
        }
    }

    pollState();
    pollLogs();
})();
