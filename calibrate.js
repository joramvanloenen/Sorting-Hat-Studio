/* Sorting Hat Studio: browser-to-Feather RP2040 USB servo calibration.
   Requires boot.py enabling usb_cdc.data (separate from the REPL console).
   Protocol: HELLO, BEGIN, MOVE jaw|brow N, HOME both, END; JSON lines back.
*/
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, Number(n)));
  const enc = new TextEncoder();
  const dec = new TextDecoder();
  const STORAGE_KEY = 'sorting-hat-feather-calibration-v1';
  let port = null, reader = null, readTask = null, writeChain = Promise.resolve();
  let active = false, channel = 'jaw', pulse = 1500, original = null;
  let received = false, captures = null, pendingTimer = null, nextPulse = null, lastPacket = '';
  let disconnecting = false;
  let idleSettings = { enabled: true, jaw_amount: 0.04, brow_amount: 0.11, speed: 1.0 };
  const pulseFrom = (cfg, v) => Math.round(cfg.min_us + (cfg.invert ? 1 - v : v) * (cfg.max_us - cfg.min_us));
  const displayPulse = n => Number.isFinite(n) ? Math.round(n) + ' µs' : '—';
  function tell(message, error = false) {
    $('saveMessage').textContent = message;
    $('saveMessage').style.color = error ? '#f0a6a0' : '#d4be9e';
  }
  function status(label, detail, live = false) {
    $('status').textContent = label;
    $('statusDetail').textContent = detail;
    $('statusDot').classList.toggle('live', live);
  }
  function ensureCapture(c) {
    const low = Number(c.min_us) || 1200, high = Number(c.max_us) || 1750;
    const min = c.invert ? high : low, max = c.invert ? low : high;
    const rest = pulseFrom({ min_us: low, max_us: high, invert: !!c.invert }, clamp(c.rest ?? 0, 0, 1));
    return { min, max, rest, edited: false, restEdited: false };
  }
  function ensureConfig() {
    if (!original) throw Error('Connect your Feather before saving calibration.');
    const config = JSON.parse(JSON.stringify(original));
    for (const id of ['jaw', 'brow']) {
      const c = captures[id];
      if (!Number.isFinite(c.min) || !Number.isFinite(c.max) || Math.abs(c.max-c.min) < 30)
        throw Error('Capture different minimum and maximum positions for ' + id + ' (at least 30 µs apart).');
      const lower = Math.min(c.min, c.max), upper = Math.max(c.min, c.max);
      config[id] = Object.assign({}, config[id], {
        min_us: lower, max_us: upper, invert: c.max < c.min,
        rest: clamp((c.rest - lower) / (upper - lower), 0, 1)
      });
      if (config[id].invert) config[id].rest = 1 - config[id].rest;
      // Captured endpoints already represent exact animation 0 and 1.
      if (c.edited) config[id].gain = 1.0;
    }
    config.audio_enabled = $('audioEnabled').checked;
    config.idle_motion = {
      enabled: !!idleSettings.enabled,
      jaw_amount: clamp(idleSettings.jaw_amount, 0, 0.15),
      brow_amount: clamp(idleSettings.brow_amount, 0, 0.30),
      speed: clamp(idleSettings.speed, 0.25, 2.0)
    };
    return config;
  }
  function updatePreview() {
    if (!original || !captures) return;
    try {
      const c = ensureConfig();
      if (typeof localStorage !== 'undefined') {
        // Preview only: actual storage happens when user explicitly saves.
      }
      return c;
    } catch (e) { return null; }
  }
  function render() {
    const ready = !!port && received && active;
    const c = captures && captures[channel];
    $('pulseSlider').value = String(pulse);
    $('pulseNumber').value = String(pulse);
    $('pulseReadout').textContent = String(pulse);
    $('minCaptured').textContent = c ? displayPulse(c.min) : '—';
    $('maxCaptured').textContent = c ? displayPulse(c.max) : '—';
    $('restCaptured').textContent = c ? displayPulse(c.rest) : '—';
    for (const id of ['selectJaw', 'selectBrow']) {
      const el = $(id);
      const selected = el.dataset.servo === channel;
      el.classList.toggle('active', selected);
      el.setAttribute('aria-pressed', String(selected));
    }
    $('modeLabel').textContent = active ? 'LIVE CALIBRATION' : received ? 'CONNECTED · IDLE' : 'WAITING FOR FEATHER';
    $('modeLabel').classList.toggle('live', active);
    for (const el of document.querySelectorAll('#pulseSlider,#pulseNumber,.step,#captureMin,#captureMax,#captureRest')) {
      el.disabled = !ready;
    }
    $('audioEnabled').disabled = !original;
    $('idleEnabled').disabled = !original;
    for (const id of ['idleJaw','idleBrow','idleSpeed']) $(id).disabled = !original;
    $('idleEnabled').checked = idleSettings.enabled;
    $('idleJaw').value = String(Math.round(idleSettings.jaw_amount * 100));
    $('idleBrow').value = String(Math.round(idleSettings.brow_amount * 100));
    $('idleSpeed').value = String(Math.round(idleSettings.speed * 100));
    $('idleJawLabel').textContent = Math.round(idleSettings.jaw_amount * 100) + '%';
    $('idleBrowLabel').textContent = Math.round(idleSettings.brow_amount * 100) + '%';
    $('idleSpeedLabel').textContent = idleSettings.speed.toFixed(2) + '×';
    $('downloadBtn').disabled = !original;
    $('saveFeatherBtn').disabled = !original || !window.showDirectoryPicker;
    $('disconnectBtn').disabled = !port || disconnecting;
    $('connectBtn').disabled = !!port || disconnecting;
  }
  function queue(command) {
    writeChain = writeChain.catch(() => {}).then(async () => {
      if (!port || !port.writable) return;
      const w = port.writable.getWriter();
      try { await w.write(enc.encode(command + '\n')); }
      finally { w.releaseLock(); }
    });
    return writeChain;
  }
  async function begin() {
    await queue('BEGIN');
  }
  function receiveLine(line) {
    let packet;
    try { packet = JSON.parse(line); } catch (e) { return; }
    if (packet.type === 'hello' && packet.version === 1 && packet.config) {
      received = true;
      original = packet.config;
      captures = { jaw: ensureCapture(original.jaw), brow: ensureCapture(original.brow) };
      $('audioEnabled').checked = original.audio_enabled !== false;
      idleSettings = {
        enabled: original.idle_motion?.enabled !== false,
        jaw_amount: clamp(original.idle_motion?.jaw_amount ?? 0.04, 0, 0.15),
        brow_amount: clamp(original.idle_motion?.brow_amount ?? 0.11, 0, 0.30),
        speed: clamp(original.idle_motion?.speed ?? 1.0, 0.25, 2.0)
      };
      pulse = captures[channel].rest;
      status('Feather connected', 'USB data connection established. Starting live calibration.', true);
      render();
      begin().catch(e => tell(e.message, true));
    } else if (packet.type === 'mode') {
      active = !!packet.active;
      if (active) {
        status('Live calibration', 'Playback paused; the slider moves the selected servo immediately.', true);
        $('lastApplied').textContent = 'Ready · move the slider';
        // Match physical servo rest position on entering calibration.
        queue('MOVE ' + channel + ' ' + pulse).catch(() => {});
      } else {
        status('Feather connected', 'Calibration ended; button playback is available.', true);
      }
      render();
    } else if (packet.type === 'position') {
      if (packet.channel === channel) $('lastApplied').textContent = 'Feather applied ' + packet.pulse_us + ' µs';
    } else if (packet.type === 'error') {
      tell('Feather: ' + (packet.message || 'Command rejected'), true);
    }
  }
  async function readLoop(openPort) {
    const lockedReader = openPort.readable.getReader();
    reader = lockedReader;
    let backlog = '';
    try {
      while (openPort === port) {
        const reply = await lockedReader.read();
        if (reply.done) break;
        backlog += dec.decode(reply.value, {stream:true});
        let end;
        while ((end = backlog.indexOf('\n')) !== -1) {
          const line = backlog.slice(0, end).trim();
          backlog = backlog.slice(end + 1);
          if (line) receiveLine(line);
        }
        if (backlog.length > 2000) backlog = '';
      }
    } catch (e) {
      if (!disconnecting) tell('USB connection lost: ' + e.message, true);
    } finally {
      try { lockedReader.releaseLock(); } catch (e) {}
      if (reader === lockedReader) reader = null;
      if (port === openPort && !disconnecting) {
        port = null; active = false; received = false;
        status('Disconnected', 'Reconnect the Feather to continue.', false);
        render();
      }
    }
  }
  async function connect() {
    if (!('serial' in navigator)) {
      status('Unsupported browser', 'Use Chrome or Edge on desktop. Firefox does not support Web Serial.', false);
      return;
    }
    try {
      const chosen = await navigator.serial.requestPort();
      await chosen.open({baudRate:115200});
      port = chosen; active = false; received = false;
      status('Connecting…', 'Waiting for CircuitPython calibration firmware.', false);
      render();
      readTask = readLoop(chosen);
      await queue('HELLO');
      setTimeout(() => {
        if (port === chosen && !received) queue('HELLO').catch(() => {});
      }, 500);
      setTimeout(() => {
        if (port === chosen && !received) {
          tell('No response. Select the CircuitPython Data port and install updated boot.py + code.py, then reconnect USB.', true);
        }
      }, 1600);
    } catch (e) {
      port = null; received = false; active = false;
      status('Not connected', 'Could not open the USB data port.', false);
      if (e.name !== 'NotFoundError') tell(e.message, true);
      render();
    }
  }
  async function disconnect() {
    if (!port || disconnecting) return;
    disconnecting = true;
    render();
    const previous = port;
    if (pendingTimer) { clearTimeout(pendingTimer); pendingTimer = null; }
    try {
      if (active) await queue('END');
    } catch (e) {}
    active = false;
    try {
      if (reader) await reader.cancel();
      if (readTask) await readTask.catch(() => {});
      await writeChain.catch(() => {});
      await previous.close();
    } catch (e) {}
    port = null; received = false; reader = null; readTask = null;
    disconnecting = false;
    status('Disconnected', 'You can reconnect to adjust another position.', false);
    $('lastApplied').textContent = 'Feather disconnected';
    render();
  }
  function scheduleMove() {
    if (!active) return;
    nextPulse = pulse;
    if (pendingTimer !== null) return;
    pendingTimer = setTimeout(() => {
      pendingTimer = null;
      if (nextPulse !== null && active) {
        const value = nextPulse; nextPulse = null;
        queue('MOVE ' + channel + ' ' + value).catch(e => tell(e.message, true));
      }
    }, 28);
  }
  function updatePulse(n) {
    if (!active || !Number.isFinite(Number(n))) return;
    pulse = Math.round(clamp(n, 900, 2100) / 5) * 5;
    $('lastApplied').textContent = 'Moving…';
    render();
    scheduleMove();
  }
  function switchChannel(id) {
    if (id !== 'jaw' && id !== 'brow') return;
    if (pendingTimer) { clearTimeout(pendingTimer); pendingTimer=null; nextPulse=null; }
    channel = id;
    pulse = captures ? captures[id].rest : 1500;
    render();
    if (active) {
      queue('HOME both').then(() => queue('MOVE ' + channel + ' ' + pulse)).catch(e => tell(e.message, true));
    }
  }
  function capture(which) {
    if (!active || !captures) return;
    captures[channel][which] = pulse;
    if (which === 'rest') captures[channel].restEdited = true;
    else captures[channel].edited = true;
    // Ensure the hardware receives the exact position we're capturing.
    queue('MOVE ' + channel + ' ' + pulse).catch(e => tell(e.message, true));
    render();
    tell((channel === 'jaw' ? 'Jaw' : 'Brow') + ': captured ' + which + ' at ' + pulse + ' µs. Save when ready.');
  }
  function persistLocal(config) {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(config)); } catch (e) {}
  }
  function downloadConfig() {
    let config;
    try { config = ensureConfig(); } catch (e) { tell(e.message, true); return; }
    persistLocal(config);
    const bytes = JSON.stringify(config, null, 2) + '\n';
    const url = URL.createObjectURL(new Blob([bytes], {type:'application/json'}));
    const a = document.createElement('a');
    a.href = url; a.download = 'config.json';
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
    tell('Downloaded config.json. Copy it to the root of CIRCUITPY to apply the new angles.');
  }
  async function saveToFeather() {
    let config;
    try { config = ensureConfig(); } catch (e) { tell(e.message, true); return; }
    if (!window.showDirectoryPicker) return downloadConfig();
    try {
      // The chooser must open in the original click gesture.
      const dir = await window.showDirectoryPicker({id:'sorting-hat-circuitpy',mode:'readwrite'});
      if (dir.name.toUpperCase() !== 'CIRCUITPY') {
        if (!confirm('Selected folder is "' + dir.name + '", not CIRCUITPY. Save config.json here anyway?')) return;
      }
      if (port && active) await queue('END');
      active = false;
      const handle = await dir.getFileHandle('config.json', {create:true});
      const writable = await handle.createWritable();
      try { await writable.write(JSON.stringify(config, null, 2) + '\n'); }
      finally { await writable.close(); }
      persistLocal(config);
      tell('Saved config.json on ' + dir.name + '. CircuitPython will restart and use the new servo angles.');
      if (port) await disconnect();
    } catch (e) {
      if (e.name !== 'AbortError') tell('Could not write CIRCUITPY: ' + e.message + '. Use Download config.json instead.', true);
    }
  }
  $('connectBtn').addEventListener('click', connect);
  $('disconnectBtn').addEventListener('click', disconnect);
  $('selectJaw').addEventListener('click', () => switchChannel('jaw'));
  $('selectBrow').addEventListener('click', () => switchChannel('brow'));
  $('pulseSlider').addEventListener('input', e => updatePulse(e.target.value));
  $('pulseNumber').addEventListener('change', e => updatePulse(e.target.value));
  document.querySelectorAll('.step').forEach(button => {
    button.addEventListener('click', () => updatePulse(pulse + Number(button.dataset.delta)));
  });
  $('captureMin').addEventListener('click', () => capture('min'));
  $('captureMax').addEventListener('click', () => capture('max'));
  $('captureRest').addEventListener('click', () => capture('rest'));
  $('saveFeatherBtn').addEventListener('click', saveToFeather);
  $('downloadBtn').addEventListener('click', downloadConfig);
  $('audioEnabled').addEventListener('change', () => tell('Audio setting changed. Save calibration to apply it.'));
  $('idleEnabled').addEventListener('change', e => {
    idleSettings.enabled = e.target.checked;
    render();
    tell('Idle motion ' + (idleSettings.enabled ? 'enabled' : 'disabled') + '. Save to apply.');
  });
  for (const [id, key] of [['idleJaw', 'jaw_amount'], ['idleBrow', 'brow_amount'], ['idleSpeed', 'speed']]) {
    $(id).addEventListener('input', e => {
      idleSettings[key] = Number(e.target.value) / 100;
      render();
      tell('Idle motion settings updated. Save to apply them on the Feather.');
    });
  }

  if (!('serial' in navigator)) status('Chrome / Edge required', 'Web Serial is not supported in this browser. Use desktop Chrome or Edge.', false);
  if (!window.showDirectoryPicker) tell('Direct save is unavailable in this browser. You can download config.json instead.');
  render();
})();
