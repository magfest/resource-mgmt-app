// Shared scan shell for CT60 stations. Exposes window.InvScan.
// A CT60 XP reports keydown as "Unidentified" and may deliver a whole code in one
// `input` event, so capture reads the field value on `input` and not the key events.
// All text from people goes in with textContent or esc().
(function (root) {
  'use strict';

  var IDLE_MS = 80;          // quiet time after the last input that ends a code
  var REPEAT_MS = 5000;      // the same code inside this window posts nothing
  // A scanner types a code in one input event or several characters a few ms apart;
  // a person on the CT60 keyboard is around 100 ms per key at the fastest.
  var BURST_CHARS = 4;
  var BURST_GAP_MS = 30;
  var BURST_SUBMIT_MS = 300; // the scanner's Enter lands this soon after its last character
  var REFOCUS_MS = 250;
  var PAUSE_SHOW_MS = 500;   // focus must stay lost this long before the paused banner shows
  var REQUEST_TIMEOUT_MS = 15000;
  var UNDO_MS = 30000;       // how long Undo stays after a finished check or count
  var WAIT_ABOVE = 5;        // more queued labels than this reads as "Waiting for printer"

  // The error vocabulary every station shares. Wording matches the design spec.
  var MESSAGES = {
    unknown: 'Not a MAGFest number: scan the asset tag',
    ambiguous: 'Two assets match: tap the one in your hand',
    repeat: function (seconds) {
      return 'Already done, ' + seconds + (seconds === 1 ? ' second' : ' seconds') + ' ago';
    },
    wrongKind: function (what, checks) {
      return 'This is ' + what + '; this station checks ' + checks;
    },
    otherStation: function (what, stationName) {
      return 'This is ' + what + '. Switch this scanner to ' + stationName + '?';
    },
    offline: 'Could not reach the server.',
    notSaved: 'NOT SAVED',
    notEnrolled: 'This scanner is not enrolled.',
    cancelled: 'Not saved.',
    blockedDone: 'A scan is not saved yet. Try again or cancel it first.',
    finishField: 'Finish or cancel the open field first.',
    lastScan: 'Wait for the last scan to finish.',
    leaveUnsent: 'Your work on this screen is not submitted. Leave and lose it?',
    signedInAlready: 'You are signed in already.',
    scanCard: 'Scan your sign-in card, or type your PIN.',
    pinLength: 'Type all 6 digits of your PIN.',
    signInCard: 'That is a sign-in card.',
    scanInNote: 'That was a scan. Type the note, or tap Cancel.',
    padEmpty: 'Type how many, then tap OK.'
  };

  // Mirrors is_card_code in app/inventory/codes.py: OP- and 12 Crockford base32 characters.
  var CARD_PATTERN = /^OP-[0123456789ABCDEFGHJKMNPQRSTVWXYZ]{12}$/;

  function isCardCode(raw) {
    return CARD_PATTERN.test(String(raw == null ? '' : raw).trim().toUpperCase());
  }

  // True when this input event is scanner output: one event adding BURST_CHARS or more,
  // or the last BURST_CHARS characters each under BURST_GAP_MS apart.
  function isBurst(gapsMs, added) {
    if (added >= BURST_CHARS) { return true; }
    var fast = 0;
    for (var i = gapsMs.length - 1; i >= 0 && gapsMs[i] < BURST_GAP_MS; i -= 1) { fast += 1; }
    return fast >= BURST_CHARS - 1;
  }

  // Words for the switch prompt. The server's message names a card on both paths,
  // so the PIN path builds its own question.
  function switchPromptText(answer, byPin) {
    return {
      text: byPin ? 'Switch to ' + answer.switch_to + '?' : 'This is ' + answer.switch_to + "'s card.",
      go: 'Switch to ' + answer.switch_to,
      keep: 'Keep ' + answer.current_name + ' signed in'
    };
  }

  function esc(text) {
    return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }

  // Turns `input` events into whole codes. A code ends on Enter, on a newline inside
  // the value, or after idleMs with no further input. Timers are injected for testing.
  function createCapture(opts) {
    var pending = '';
    var timer = null;
    var idleMs = opts.idleMs == null ? IDLE_MS : opts.idleMs;

    function flush() {
      if (timer !== null) { opts.cancel(timer); timer = null; }
      var code = pending.trim();
      pending = '';
      opts.clear();
      if (code) { opts.deliver(code); }
    }
    return {
      input: function (value) {
        var cut = /[\r\n]/.exec(value);
        if (cut) {
          pending = value.slice(0, cut.index);
          flush();
          return;
        }
        pending = value;
        if (timer !== null) { opts.cancel(timer); }
        timer = opts.schedule(flush, idleMs);
      },
      enter: function (value) {
        if (typeof value === 'string') { pending = value; }
        flush();
      }
    };
  }

  // Remembers codes whose scan answered ok. check() returns whole seconds since the
  // same code was recorded inside the window, or null. It records nothing. forget()
  // drops a code whose write was undone, so a rescan of it is a new scan.
  function createRepeatGuard(windowMs) {
    var seen = {};
    return {
      check: function (code, nowMs) {
        if (Object.prototype.hasOwnProperty.call(seen, code) && nowMs - seen[code] < windowMs) {
          return Math.max(1, Math.floor((nowMs - seen[code]) / 1000));
        }
        return null;
      },
      record: function (code, nowMs) {
        Object.keys(seen).forEach(function (k) {
          if (nowMs - seen[k] >= windowMs) { delete seen[k]; }
        });
        seen[code] = nowMs;
      },
      forget: function (code) { delete seen[code]; }
    };
  }

  // Runs scans one at a time. onScan(code) returns a promise; the next scan starts when
  // it settles. A code is recorded in the guard only when the answer holds ok: true.
  // submit() returns {queued: true}, {dropped: true} for a code already waiting or in
  // flight, or {repeat: seconds} for a code answered ok inside the guard window.
  function createScanQueue(opts) {
    var waiting = [];
    var active = null;
    var running = false;

    function pump() {
      if (running || !waiting.length) { return; }
      running = true;
      active = waiting.shift();
      var code = active;
      var result;
      try { result = Promise.resolve(opts.onScan(code)); } catch (e) { result = Promise.reject(e); }
      result.then(function (answer) {
        if (answer && answer.ok === true) { opts.guard.record(code, opts.now()); }
      }, function () { /* a failed scan is forgotten, so a rescan runs */ }).then(function () {
        running = false;
        active = null;
        pump();
      });
    }
    return {
      submit: function (code) {
        if (active === code || waiting.indexOf(code) !== -1) { return {dropped: true}; }
        var ago = opts.guard.check(code, opts.now());
        if (ago !== null) { return {repeat: ago}; }
        waiting.push(code);
        pump();
        return {queued: true};
      },
      size: function () { return waiting.length + (running ? 1 : 0); },
      forget: function (code) { opts.guard.forget(code); }
    };
  }

  // Writes go one at a time in call order. send(path, payload) resolves with an answer,
  // or rejects when the request failed; the write then blocks, and later writes wait,
  // until retry() resends the same payload or cancel() resolves it as not saved.
  function createWriteQueue(opts) {
    var jobs = [];
    var running = false;
    var blocked = null;
    var drains = [];

    function release(clear) { drains.splice(0).forEach(function (d) { d(clear); }); }
    function attempt(job) {
      opts.send(job.path, job.payload).then(function (answer) {
        jobs.shift();
        running = false;
        blocked = null;
        job.resolve(answer);
        if (!jobs.length) { release(true); }
        pump();
      }, function () {
        blocked = job;
        release(false);
        opts.onBlock(job);
      });
    }
    function pump() {
      if (running || !jobs.length) { return; }
      running = true;
      attempt(jobs[0]);
    }
    return {
      write: function (path, payload) {
        return new Promise(function (resolve) {
          jobs.push({path: path, payload: payload, resolve: resolve});
          pump();
        });
      },
      retry: function () {
        if (!blocked) { return; }
        var job = blocked;
        blocked = null;
        opts.onUnblock();
        attempt(job);
      },
      cancel: function () {
        if (!blocked) { return null; }
        var job = blocked;
        var answer = {ok: false, cancelled: true, message: MESSAGES.cancelled};
        blocked = null;
        jobs.shift();
        running = false;
        opts.onUnblock();
        job.resolve(answer);
        if (!jobs.length) { release(true); }
        pump();
        return answer;
      },
      pending: function () { return jobs.length; },
      isBlocked: function () { return blocked !== null; },
      // Resolves true when no write is left, or false if a write blocks first.
      drain: function () {
        if (blocked) { return Promise.resolve(false); }
        if (!jobs.length) { return Promise.resolve(true); }
        return new Promise(function (resolve) { drains.push(resolve); });
      }
    };
  }

  // Shows the paused banner only after focus has stayed lost for delayMs.
  // suspended() is true while a text field owns focus on purpose.
  function createPauseWatch(opts) {
    var timer = null;
    function clear() { if (timer !== null) { opts.cancel(timer); timer = null; } }
    return {
      lost: function () {
        clear();
        timer = opts.schedule(function () {
          timer = null;
          if (!opts.suspended()) { opts.show(); }
        }, opts.delayMs);
      },
      regained: function () { clear(); opts.hide(); },
      hide: function () { clear(); opts.hide(); }
    };
  }

  // Sorts a finished request into an answer, a fatal stop, or a retry. `data` is the
  // parsed body, or undefined when the body was not JSON.
  function interpretResponse(status, redirected, data) {
    if (status >= 500) { return {type: 'retry'}; }
    if (status === 403) {
      var enrolled = data && data.enrolled === false;
      var text = !enrolled && data && data.message ? data.message : MESSAGES.notEnrolled;
      return {type: 'fatal', message: text};
    }
    if (data === undefined) {
      return redirected ? {type: 'fatal', message: MESSAGES.notEnrolled} : {type: 'retry'};
    }
    return {type: 'answer', data: data};
  }

  // The print station is not polling, or the queue is long. Takes a print answer.
  function printerWaiting(answer) {
    return answer.station_seen === false || answer.waiting > WAIT_ABOVE;
  }

  // While the flag flow owns the screen, a station prompt is held and only the latest one
  // draws when the flow closes. draw(fn, fromFlow) runs fn now and returns true, or holds it.
  function createPromptGate() {
    var open = false;
    var held = null;
    return {
      open: function () { open = true; held = null; },
      close: function () { var fn = held; open = false; held = null; return fn; },
      isOpen: function () { return open; },
      draw: function (fn, fromFlow) {
        if (open && !fromFlow) { held = fn; return false; }
        fn();
        return true;
      }
    };
  }

  // A scan sounds ok only when it moved the flag flow from a scan step to a pick step.
  function flagScanSound(before, after) {
    var waiting = before === 'offer' || before === 'scan';
    return waiting && (after === 'reason' || after === 'choices') ? 'ok' : 'error';
  }

  // Offers "Undo" for a window after a finished check or count. offer() opens it; tap()
  // sends one request and returns the same promise to a repeat tap; scan() and write()
  // close it. scan() returns a promise while an undo is in flight, so the scan waits for
  // the undo to settle, or null. send(id) resolves with the server answer. A confirmed
  // undo passes the spec's scanned code to forget(), so the repeat guard lets a rescan run.
  function createUndoControl(opts) {
    var spec = null;
    var at = 0;
    var id = null;
    var open = false;
    var flight = null;
    var closeOnSettle = false;

    function live() { return open && opts.now() - at < opts.windowMs; }
    function close() { open = false; if (flight) { closeOnSettle = true; } }
    function change() { if (opts.onChange) { opts.onChange(); } }
    return {
      offer: function (next) {
        spec = next;
        id = opts.mint ? opts.mint() : 'undo-' + at + '-' + Math.random();
        at = opts.now();
        open = true;
        closeOnSettle = false;
        change();
      },
      view: function () {
        var shown = live();
        return {visible: shown, busy: flight !== null,
                text: spec ? 'Undo ' + spec.kind + ' of ' + spec.name : ''};
      },
      spec: function () { return spec; },
      tap: function () {
        if (flight) { return flight; }
        if (!live()) { open = false; return Promise.resolve(null); }
        var sent;
        try { sent = Promise.resolve(opts.send(id)); } catch (e) { sent = Promise.reject(e); }
        flight = sent.then(function (answer) { return answer || {ok: false}; }, function () {
          return {ok: false, message: MESSAGES.offline};
        }).then(function (answer) {
          var finished = answer.ok === true || (answer.cancelled !== true && answer.message !== MESSAGES.offline);
          flight = null;
          if (answer.ok === true && spec && spec.code && opts.forget) { opts.forget(spec.code); }
          if (finished || closeOnSettle || !live()) { open = false; }
          closeOnSettle = false;
          change();
          return answer;
        });
        change();
        return flight;
      },
      scan: function () {
        var waiting = flight;
        close();
        change();
        return waiting ? waiting.then(function () {}) : null;
      },
      write: function () { close(); change(); }
    };
  }

  // What a resolve answer gives the flag flow: {subject}, {choices}, or null when nothing is flaggable.
  // An asset found by name has a unit_id, since its typed text resolves no number.
  function flagLookup(answer) {
    function named(card) { return [card.title, card.tag].filter(Boolean).join(' '); }
    if (answer.kind === 'CONTAINER' || answer.kind === 'UNIT') {
      return {subject: answer.unit_id != null
        ? {unitId: answer.unit_id, label: named(answer.card)}
        : {code: answer.code, label: named(answer.card)}};
    }
    if (answer.kind === 'AMBIGUOUS' && answer.candidates.length &&
        answer.candidates.every(function (c) { return c.unit_id != null; })) {
      return {choices: answer.candidates.map(function (c) {
        return {unitId: c.unit_id, label: named(c.card)};
      })};
    }
    return null;
  }

  // The server's labels.shape(): spaces and hyphens dropped, O read as 0, I and L as 1.
  // Returns the code, or null when the value is not label-shaped.
  function labelCode(raw, alphabet, length) {
    var text = String(raw == null ? '' : raw).replace(/[\s-]/g, '').toUpperCase()
      .replace(/O/g, '0').replace(/[IL]/g, '1');
    if (!alphabet || text.length !== length) { return null; }
    for (var i = 0; i < text.length; i++) {
      if (alphabet.indexOf(text.charAt(i)) === -1) { return null; }
    }
    return text;
  }

  // The route and body for an undo tap: the spec's own url and payload, else the default route.
  function undoRequest(spec, defaultUrl, id) {
    return {path: spec && spec.url ? spec.url : defaultUrl,
            payload: Object.assign({}, spec && spec.payload, {client_request_id: id})};
  }

  var pure = {undoRequest: undoRequest, createUndoControl: createUndoControl, printerWaiting: printerWaiting, createPromptGate: createPromptGate,
              flagScanSound: flagScanSound, flagLookup: flagLookup, createCapture: createCapture, createRepeatGuard: createRepeatGuard,
              createScanQueue: createScanQueue, createWriteQueue: createWriteQueue,
              createPauseWatch: createPauseWatch, interpretResponse: interpretResponse,
              isCardCode: isCardCode, switchPromptText: switchPromptText, isBurst: isBurst,
              labelCode: labelCode,
              MESSAGES: MESSAGES, esc: esc, IDLE_MS: IDLE_MS, REPEAT_MS: REPEAT_MS};
  if (typeof module !== 'undefined' && module.exports) { module.exports = pure; }
  if (typeof document === 'undefined') { return; }

  var body = document.getElementById('scan-body');
  var field = document.getElementById('scan-input');
  var msg = document.getElementById('msg');
  var panel = document.getElementById('panel');
  var paused = document.getElementById('paused');
  var doneBtn = document.getElementById('done-btn');
  var flagBtn = document.getElementById('flag-btn');
  var flagPanel = document.getElementById('flag-panel');
  var undoSlot = document.getElementById('undo-slot');
  var host = panel;         // where choose, askText and numberPad draw; the flag flow borrows it
  var notSaved = document.getElementById('not-saved');
  var switchAsk = document.getElementById('switch-ask');
  var asking = false;       // an askText field owns focus
  var closeAsk = null;      // closes the open askText with no answer
  var blocked = false;      // a write failed; scanning waits for Try again or Cancel
  var stopped = null;       // message shown once the server refuses this scanner
  var leaving = false;      // the page is navigating on purpose; skip the unload prompt
  var signing = false;      // a sign-in request or the switch prompt is open; scans wait
  var leaveHolds = [];      // station callbacks: true while the page holds work not yet sent
  var audio = null;
  var gate = createPromptGate();   // holds station prompts while the flag flow is open
  var scansBusy = function () { return false; };   // start() replaces it with the scan queue size
  var forgetScan = function () {};                 // start() replaces it with the repeat guard's forget
  var activityHooks = [];  // station callbacks run on a tap in the flag flow

  function newId() {
    if (root.crypto && root.crypto.randomUUID) { return root.crypto.randomUUID(); }
    return 'r-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
  }

  // Resolves with the parsed JSON, including ok:false answers. Rejects when the request
  // fails or times out. A refusal by the device guard rejects with err.fatal set.
  // The timer runs until the body has been read, so a stalled body also times out.
  function post(path, payload) {
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, REQUEST_TIMEOUT_MS);
    var finished = fetch(path, {
      method: 'POST', credentials: 'same-origin', signal: controller.signal,
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
    }).then(function (r) {
      return r.json().then(function (data) { return {r: r, data: data}; }, function (err) {
        if (controller.signal.aborted) { throw err; }
        return {r: r, data: undefined};
      });
    });
    return finished.then(function (res) {
      clearTimeout(timer);
      var verdict = interpretResponse(res.r.status, res.r.redirected, res.data);
      if (verdict.type === 'answer') { return verdict.data; }
      var err = new Error(verdict.type);
      if (verdict.type === 'fatal') { err.fatal = verdict.message; }
      throw err;
    }, function (err) { clearTimeout(timer); throw err; });
  }

  function clearPanel() { host.textContent = ''; }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text != null) { node.textContent = text; }
    return node;
  }

  function showMessage(text, tone) {
    msg.textContent = text || '';
    msg.className = 'msg ' + (tone || 'info');
  }

  function showPanel(html) { panel.innerHTML = html; }

  function beep(freq, ms, when) {
    try {
      var Ctx = root.AudioContext || root.webkitAudioContext;
      if (!Ctx) { return; }
      audio = audio || new Ctx();
      if (audio.state === 'suspended') { audio.resume(); }
      var osc = audio.createOscillator();
      var gain = audio.createGain();
      osc.frequency.value = freq;
      gain.gain.value = 0.15;
      osc.connect(gain);
      gain.connect(audio.destination);
      var start = audio.currentTime + (when || 0);
      osc.start(start);
      osc.stop(start + ms / 1000);
    } catch (e) { /* sound is a nicety; the flash and vibration still happen */ }
  }

  function feedback(kind) {
    var ok = kind === 'ok';
    body.classList.remove('flash-ok', 'flash-error');
    body.classList.add(ok ? 'flash-ok' : 'flash-error');
    setTimeout(function () { body.classList.remove('flash-ok', 'flash-error'); }, 250);
    if (navigator.vibrate) { navigator.vibrate(ok ? 60 : [200, 100, 200]); }
    if (ok) { beep(880, 80); } else { beep(220, 200); beep(220, 200, 0.3); }
  }

  function stopWith(text) {
    stopped = text;
    feedback('error');
    showMessage(text, 'error');
  }

  // An idle shift answers need_name and the server refused the request in progress.
  // Station-local work is lost on leaving: unsent Count lines and an open check.
  function goToWho() {
    leaving = true;
    root.location.href = body.dataset.whoUrl;
  }

  function checked(answer) {
    if (answer && answer.need_name) { goToWho(); }
    return answer;
  }

  function sendOnce(path, payload) {
    return post(path, payload).then(checked, function (err) {
      if (err && err.fatal) {
        stopWith(err.fatal);
        return {ok: false, message: err.fatal, fatal: true};
      }
      throw err;
    });
  }

  function showNotSaved() {
    blocked = true;
    asking = false;
    if (closeAsk) { closeAsk(null); }
    notSaved.hidden = false;
    body.classList.add('not-saved-on');
    feedback('error');
  }

  function hideNotSaved() {
    blocked = false;
    notSaved.hidden = true;
    body.classList.remove('not-saved-on');
    if (msg.textContent === MESSAGES.blockedDone) { showMessage('', 'info'); }
  }

  var writes = createWriteQueue({send: sendOnce, onBlock: showNotSaved, onUnblock: hideNotSaved});

  // Undo goes through the write queue, so a failed save shows NOT SAVED and retries with its id.
  var undoTimer = null;
  var undoCtl = createUndoControl({
    now: Date.now, windowMs: UNDO_MS, mint: newId,
    // A spec with a url undoes through that route; the default undoes a check or count.
    send: function (id) {
      var req = undoRequest(undoCtl.spec(), body.dataset.undoUrl, id);
      return writes.write(req.path, req.payload);
    },
    forget: function (code) { forgetScan(code); },
    onChange: function () { renderUndo(); }
  });

  function renderUndo() {
    if (!undoSlot) { return; }
    var view = undoCtl.view();
    undoSlot.textContent = '';
    undoSlot.hidden = !view.visible;
    if (!view.visible) { return; }
    var b = el('button', 'choice undo-btn', view.text);
    b.type = 'button';
    b.disabled = view.busy;
    b.addEventListener('click', tapUndo);
    undoSlot.appendChild(b);
  }

  function tapUndo() {
    var spec = undoCtl.spec();
    undoCtl.tap().then(function (answer) {
      if (!answer || answer.cancelled || answer.fatal || answer.need_name) { return; }
      showMessage(answer.message, answer.ok ? 'ok' : 'error');
      feedback(answer.ok ? 'ok' : 'error');
      if (answer.ok && spec && spec.onUndone) { spec.onUndone(); }
    });
  }

  // A station calls this after a finished check or submitted count: {kind: 'check' | 'count',
  // name: 'FEST10001', onUndone: fn}. The button hides itself after 30 seconds.
  // A url and payload in the spec send the undo to that route instead. A code in the
  // spec names the scan that made the write; a confirmed undo lets that code scan again.
  function offerUndo(spec) {
    undoCtl.offer(spec);
    if (undoTimer !== null) { clearTimeout(undoTimer); }
    undoTimer = setTimeout(function () { undoTimer = null; renderUndo(); }, UNDO_MS + 50);
  }

  // A retry reuses the payload and its request id, so the server stores the answer once.
  // A caller may pass its own id and reuse it, so a repeat tap sends the same request.
  function write(path, data, requestId) {
    // A flag leaves the undo window open; any other write closes it.
    if (path !== body.dataset.flagUrl) { undoCtl.write(); }
    return writes.write(path, Object.assign({}, data, {client_request_id: requestId || newId()}));
  }

  // Mints a request id for a caller that holds one across several taps.
  function requestId() { return newId(); }

  function read(path, data) {
    return post(path, data || {}).then(checked, function (err) {
      if (err && err.fatal) {
        stopWith(err.fatal);
        return {ok: false, message: err.fatal, fatal: true};
      }
      return {ok: false, message: MESSAGES.offline};
    });
  }

  function drawChoose(options, onPick, note) {
    clearPanel();
    options.forEach(function (option) {
      var label = typeof option === 'string' ? option : option.label;
      var value = typeof option === 'string' ? option : option.value;
      var button = el('button', 'choice', option.lines ? null : label);
      // Lines stack name, item and details; the first is the large one.
      (option.lines || []).forEach(function (line, i) {
        if (line) { button.appendChild(el('span', i === 0 ? 'choice-main' : 'choice-sub', line)); }
      });
      button.type = 'button';
      button.addEventListener('click', function () { onPick(value); });
      host.appendChild(button);
    });
    if (note) { host.appendChild(el('p', 'hint', note)); }
  }

  function focusCapture() { if (!asking) { field.focus(); } }

  // opts.noScans refuses scanner output, for free text that other people read later.
  function drawAskText(label, onDone, opts) {
    opts = opts || {};
    asking = true;
    paused.hidden = true;
    clearPanel();
    var wrap = el('form', 'text-ask');
    var name = el('label', null, label);
    var input = el('input');
    input.type = 'text';
    input.autocomplete = 'off';
    name.appendChild(input);
    var warn = el('p', 'hint');
    var ok = el('button', 'choice', 'OK');
    ok.type = 'submit';
    var cancel = el('button', 'choice', 'Cancel');
    cancel.type = 'button';
    wrap.appendChild(name);
    wrap.appendChild(warn);
    wrap.appendChild(ok);
    wrap.appendChild(cancel);
    host.appendChild(wrap);
    // The on-screen keyboard covers the lower half; keep the box and its buttons above it.
    function keepInView() { if (wrap.scrollIntoView) { wrap.scrollIntoView({block: 'end'}); } }
    var viewport = root.visualViewport || null;
    if (viewport) { viewport.addEventListener('resize', keepInView); }
    input.addEventListener('focus', keepInView);
    var last = '';
    var lastAt = null;
    var gaps = [];
    var runStart = '';
    var burstAt = null;
    if (opts.noScans) {
      input.addEventListener('input', function (e) {
        var now = Date.now();
        // The wedge types characters. A suggestion, autocorrect, paste or Backspace is
        // the person's own edit, and it ends any run.
        if ((e && e.inputType && e.inputType !== 'insertText')
            || input.value.length <= last.length) {
          gaps.length = 0;
          lastAt = null;
          last = input.value;
          return;
        }
        var gap = lastAt === null ? Infinity : now - lastAt;
        lastAt = now;
        if (gap >= BURST_GAP_MS) { runStart = last; }
        gaps.push(gap);
        if (gaps.length > BURST_CHARS) { gaps.shift(); }
        if (isBurst(gaps, input.value.length - last.length)) {
          input.value = runStart;
          burstAt = now;
          warn.textContent = MESSAGES.scanInNote;
        }
        last = input.value;
      });
    }
    function close(value) {
      asking = false;
      closeAsk = null;
      if (viewport) { viewport.removeEventListener('resize', keepInView); }
      clearPanel();
      focusCapture();
      onDone(value);
    }
    closeAsk = close;
    wrap.addEventListener('submit', function (e) {
      e.preventDefault();
      if (burstAt !== null && Date.now() - burstAt < BURST_SUBMIT_MS) { return; }
      close(input.value.trim());
    });
    cancel.addEventListener('click', function () { close(null); });
    input.focus();
  }

  // Calls onDone({quantity, entered, packs, about}) or onDone(null) on Cancel.
  // quantity is in base units: entered times packSize when Packs is on.
  // opts.lines are text lines above the readout; opts.actions are {label, onPick}
  // buttons drawn before Cancel.
  var BACKSPACE_SVG = '<svg viewBox="0 0 24 24" width="30" height="30" fill="none" stroke="currentColor" '
    + 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    + '<path d="M21 5H9l-6 7 6 7h12a1 1 0 0 0 1-1V6a1 1 0 0 0-1-1z"/><path d="M17 9l-6 6M11 9l6 6"/></svg>';

  function drawNumberPad(opts, onDone) {
    // A start value fills the readout and the first digit replaces it, so OK alone accepts it.
    var digits = opts.start ? String(opts.start) : '';
    var replacing = !!opts.start;
    var packs = false;
    var about = false;
    clearPanel();
    var pad = el('div', 'pad');
    (opts.lines || []).forEach(function (line) { pad.appendChild(el('p', 'pad-line', line)); });
    var readout = el('div', 'readout');
    pad.appendChild(readout);
    function refresh() {
      if (!digits) {
        // An empty readout asks; a 0 here read as a number someone had typed.
        readout.className = 'readout hint';
        readout.textContent = about ? 'Type an estimate'
          : packs ? 'Type packs of ' + opts.packSize : 'Type a number';
        return;
      }
      var text = digits;
      if (packs) { text += ' packs of ' + opts.packSize; }
      if (about) { text = 'about ' + text; }
      readout.className = 'readout';
      readout.textContent = text;
    }
    refresh();
    var keys = el('div', 'keys');
    function key(label, handler, className) {
      var b = el('button', className, label);
      b.type = 'button';
      b.addEventListener('click', handler);
      keys.appendChild(b);
      return b;
    }
    function fresh() { if (replacing) { digits = ''; replacing = false; } }
    // Phone order, the same as the sign-in PIN pad; people key by position, not by reading.
    ['1', '2', '3', '4', '5', '6', '7', '8', '9'].forEach(function (d) {
      key(d, function () { fresh(); if (digits.length < 7) { digits += d; refresh(); } });
    });
    // A backspace icon, not "Back": every other Back on these screens leaves the screen.
    var del = key(null, function () { replacing = false; digits = digits.slice(0, -1); refresh(); });
    var icon = el('span', 'key-icon');
    icon.innerHTML = BACKSPACE_SVG;
    del.appendChild(icon);
    del.appendChild(el('span', 'sr-only', 'Delete'));
    key('0', function () { fresh(); if (digits && digits.length < 7) { digits += '0'; refresh(); } });
    key('OK', function () {
      if (!digits) { showMessage(MESSAGES.padEmpty, 'error'); return; }
      var entered = parseInt(digits, 10);
      onDone({quantity: packs ? entered * opts.packSize : entered, entered: entered,
              packs: packs, about: about});
    }, 'pad-ok');
    pad.appendChild(keys);
    var extras = el('div', 'actions');
    if (opts.packSize) {
      var p = el('button', null, 'Packs of ' + opts.packSize);
      p.type = 'button';
      p.addEventListener('click', function () { packs = !packs; refresh(); });
      extras.appendChild(p);
    }
    if (opts.allowAbout) {
      var a = el('button', null, 'Estimate');
      a.type = 'button';
      a.addEventListener('click', function () { about = !about; refresh(); });
      extras.appendChild(a);
    }
    (opts.actions || []).forEach(function (action) {
      var b = el('button', null, action.label);
      b.type = 'button';
      b.addEventListener('click', action.onPick);
      extras.appendChild(b);
    });
    var cancel = el('button', 'pad-cancel', 'Cancel');
    cancel.type = 'button';
    cancel.addEventListener('click', function () { onDone(null); });
    extras.appendChild(cancel);
    pad.appendChild(extras);
    host.appendChild(pad);
  }

  // Station prompts go through the gate; the flag flow draws with the draw* functions directly.
  function choose(options, onPick, note) {
    gate.draw(function () { drawChoose(options, onPick, note); });
  }
  function askText(label, onDone, opts) {
    gate.draw(function () { drawAskText(label, onDone, opts); });
  }
  function numberPad(opts, onDone) {
    gate.draw(function () { drawNumberPad(opts, onDone); });
  }

  // A station reports what Flag should offer: {code, label} or {unitId, label}, or null when
  // nothing on its screen can be flagged.
  var flagSubject = null;
  function setFlagSubject(subject) { flagSubject = subject || null; }

  var flagFlow = null;
  var flagSaved = null;     // the message line and panel as they were when the flow opened

  function flagLine(text, tone) {
    if (text) { flagPanel.appendChild(el('p', 'msg ' + (tone || 'info'), text)); }
  }

  function flagButton(text, className, onClick) {
    var b = el('button', className, text);
    b.type = 'button';
    b.addEventListener('click', onClick);
    flagPanel.appendChild(b);
  }

  function drawFlag(view) {
    flagPanel.textContent = '';
    var tone = view.message && view.step !== 'scan' ? 'error' : 'info';
    if (view.step === 'offer') {
      flagLine(view.message, tone);
      flagButton('Flag ' + view.label, 'choice primary', function () { flagFlow.useSubject(); });
      flagButton('Scan something else', 'choice', function () { flagFlow.scanElse(); });
      flagButton('Cancel', 'choice', function () { flagFlow.cancel(); });
    } else if (view.step === 'scan') {
      flagLine(view.message, view.message === root.InvFlagFlow.MESSAGES.scan ? 'info' : 'error');
      flagButton('Cancel', 'choice', function () { flagFlow.cancel(); });
    } else if (view.step === 'looking') {
      flagLine('Checking the scan.', 'info');
      flagButton('Cancel', 'choice', function () { flagFlow.cancel(); });
    } else if (view.step === 'choices') {
      flagLine(root.InvFlagFlow.MESSAGES.pickUnit, 'info');
      view.choices.forEach(function (c) {
        flagButton(c.label, 'choice', function () { flagFlow.chooseSubject(c); });
      });
      flagButton('Cancel', 'choice', function () { flagFlow.cancel(); });
    } else if (view.step === 'reason') {
      flagLine(view.message, 'error');
      flagLine('Flag ' + view.label, 'info');
      view.reasons.forEach(function (r) {
        flagButton(r.label, 'choice', function () { flagFlow.pickReason(r.code); });
      });
      flagButton('Cancel', 'choice', function () { flagFlow.cancel(); });
    } else if (view.step === 'note') {
      host = flagPanel;
      drawAskText(view.message || 'What is wrong?', function (text) {
        if (flagFlow.isOpen()) { flagFlow.submitNote(text); }
      }, {noScans: true});
    } else if (view.step === 'saving') {
      flagLine('Saving.', 'info');
    }
  }

  function closeFlag(result) {
    host = panel;
    flagPanel.textContent = '';
    flagPanel.hidden = true;
    panel.hidden = false;
    msg.hidden = false;
    if (result.saved) {
      showMessage(result.text, 'ok');
      feedback('ok');
    } else if (stopped) {
      showMessage(stopped, 'error');
    } else if (flagSaved) {
      msg.textContent = flagSaved.text;
      msg.className = flagSaved.className;
    }
    flagSaved = null;
    renderUndo();
    // The latest prompt a station tried to draw during the flow draws now.
    var held = gate.close();
    if (held) { held(); }
    focusCapture();
  }

  // What a scan means to the flag flow: a container or one asset can be flagged.
  function lookupFlag(code) {
    return read(body.dataset.resolveUrl, {code: code}).then(function (answer) {
      if (!answer.ok) { return {message: answer.message}; }
      return flagLookup(answer) || {message: root.InvFlagFlow.MESSAGES.container};
    });
  }

  function openFlag() {
    if (!flagFlow || flagFlow.isOpen()) { return; }
    if (blocked) { showMessage(MESSAGES.blockedDone, 'error'); return; }
    if (asking) { showMessage(MESSAGES.finishField, 'error'); return; }
    if (stopped) { showMessage(stopped, 'error'); return; }
    if (scansBusy() || writes.pending() > 0) { showMessage(MESSAGES.lastScan, 'error'); return; }
    gate.open();
    if (undoSlot) { undoSlot.hidden = true; }
    flagSaved = {text: msg.textContent, className: msg.className};
    panel.hidden = true;
    msg.hidden = true;
    flagPanel.hidden = false;
    host = flagPanel;
    flagFlow.open(flagSubject);
  }

  function tapActivity() { activityHooks.forEach(function (fn) { fn(); }); }

  // A station registers a function that runs on a tap in the flag flow, which its own
  // panel never sees. Count and Check use it to keep the shift alive.
  function onActivity(fn) { activityHooks.push(fn); }

  function holdsWork() { return leaveHolds.some(function (fn) { return fn(); }); }

  // A station registers a function that returns true while it holds unsent work.
  function holdLeave(fn) { leaveHolds.push(fn); }

  // Sign out and Switch both leave the station: send queued writes, ask before dropping
  // unsent station work, post, then go to `next`. Resolves true only when the page leaves.
  // It navigates with the unload prompt off, so unsent work needs its own question.
  function leaveWith(path, payload, next) {
    if (writes.isBlocked()) { showMessage(MESSAGES.blockedDone, 'error'); return Promise.resolve(false); }
    if (holdsWork() && !root.confirm(MESSAGES.leaveUnsent)) { return Promise.resolve(false); }
    return writes.drain().then(function (clear) {
      if (!clear) { showMessage(MESSAGES.blockedDone, 'error'); return null; }
      return read(path, payload);
    }).then(function (answer) {
      if (!answer) { return false; }
      if (answer.ok) { leaving = true; root.location.href = next; return true; }
      if (!answer.need_name) { showMessage(answer.message, 'error'); }
      return false;
    });
  }

  function closeSwitch() {
    switchAsk.hidden = true;
    signing = false;
  }

  // Keep leaves the station exactly as it was, an open count included.
  function askSwitch(answer, payload) {
    var words = switchPromptText(answer, payload.pin != null);
    var go = document.getElementById('switch-go');
    var keep = document.getElementById('switch-keep');
    document.getElementById('switch-text').textContent = words.text;
    go.textContent = words.go;
    keep.textContent = words.keep;
    go.onclick = function () {
      switchAsk.hidden = true;
      var url = body.dataset.signedInUrl;
      leaveWith(body.dataset.signInUrl, Object.assign({}, payload, {switch: true}), url)
        .then(function (left) { if (!left) { signing = false; } });
    };
    keep.onclick = closeSwitch;
    switchAsk.hidden = false;
  }

  // Sends {card} or {pin}. Only one sign-in runs at a time; a second scan meanwhile is refused.
  function signIn(payload) {
    if (signing) { feedback('error'); return Promise.resolve(null); }
    signing = true;
    return read(body.dataset.signInUrl, payload).then(function (answer) {
      if (answer.ok && !answer.already) {
        feedback('ok');
        leaving = true;
        root.location.href = body.dataset.signedInUrl + (answer.flag_notice
          ? '?notice=' + encodeURIComponent(answer.flag_notice) : '');
        return answer;
      }
      if (answer.switch_to) {
        feedback('ok');
        askSwitch(answer, payload);
        return answer;
      }
      signing = false;
      if (answer.ok) {
        feedback('ok');
        showMessage(MESSAGES.signedInAlready, 'ok');
      } else if (!answer.fatal) {
        feedback('error');
        showMessage(answer.message, 'error');
      }
      return answer;
    });
  }

  // A sign-in can leave one notice for the station, such as a held flag going out. It shows
  // once; dropping it from the address keeps a reload from showing it again.
  var startNoticeText = '';

  function showNotice() {
    var query = root.location && root.location.search;
    var match = query ? /[?&]notice=([^&]*)/.exec(query) : null;
    if (!match) { return; }
    var text = decodeURIComponent(match[1].replace(/\+/g, ' '));
    startNoticeText = text;
    if (text) { showMessage(text, 'info'); }
    if (root.history && root.history.replaceState) {
      root.history.replaceState(null, '', root.location.pathname);
    }
  }

  function start(config) {
    var scans = createScanQueue({
      onScan: config.onScan, guard: createRepeatGuard(REPEAT_MS), now: Date.now
    });
    scansBusy = function () { return scans.size() > 0; };
    forgetScan = function (code) { scans.forget(code); };
    var pauseWatch = createPauseWatch({
      delayMs: PAUSE_SHOW_MS,
      schedule: function (fn, ms) { return setTimeout(fn, ms); },
      cancel: function (handle) { clearTimeout(handle); },
      suspended: function () { return asking; },
      show: function () { paused.hidden = false; },
      hide: function () { paused.hidden = true; }
    });
    function submitScan(code) {
      var outcome = scans.submit(code);
      if (outcome.repeat != null) {
        feedback('error');
        showMessage(MESSAGES.repeat(outcome.repeat), 'info');
      }
    }
    var capture = createCapture({
      deliver: function (code) {
        if (stopped) { feedback('error'); showMessage(stopped, 'error'); return; }
        if (blocked) { feedback('error'); return; }
        if (signing) { feedback('error'); return; }
        // A card signs in from any screen. No station, flag step or undo ever sees one.
        if (isCardCode(code)) { signIn({card: code}); return; }
        // While the flag flow is open the station sees no scans, so its promise never starts.
        if (flagFlow && flagFlow.isOpen()) {
          var before = flagFlow.step();
          flagFlow.scan(code).then(function () {
            feedback(flagScanSound(before, flagFlow.step()));
          });
          return;
        }
        // A scan closes the undo window; one that arrives mid-undo runs after the undo settles.
        var waiting = undoCtl.scan();
        if (waiting) { waiting.then(function () { submitScan(code); }); return; }
        submitScan(code);
      },
      schedule: function (fn, ms) { return setTimeout(fn, ms); },
      cancel: function (handle) { clearTimeout(handle); },
      clear: function () { field.value = ''; }
    });
    if (flagBtn && flagPanel && root.InvFlagFlow) {
      flagFlow = root.InvFlagFlow.createFlagFlow({
        mint: newId, lookup: lookupFlag, show: drawFlag, done: closeFlag,
        save: function (payload, id) { return write(body.dataset.flagUrl, payload, id); }
      });
      flagBtn.addEventListener('click', function () { tapActivity(); openFlag(); });
      flagPanel.addEventListener('click', tapActivity);
    }
    field.addEventListener('input', function () { capture.input(field.value); });
    field.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') { e.preventDefault(); capture.enter(field.value); }
    });
    field.addEventListener('blur', function () { if (!asking) { pauseWatch.lost(); } });
    field.addEventListener('focus', function () { pauseWatch.regained(); });
    document.addEventListener('click', focusCapture);
    setInterval(function () { if (!asking && document.activeElement !== field) { field.focus(); } },
                REFOCUS_MS);
    document.getElementById('not-saved-again').addEventListener('click', function () {
      writes.retry();
    });
    document.getElementById('not-saved-cancel').addEventListener('click', function () {
      var answer = writes.cancel();
      if (answer) { showMessage(answer.message, 'error'); }
    });
    root.addEventListener('beforeunload', function (e) {
      if (!leaving && (writes.pending() > 0 || holdsWork())) {
        e.preventDefault();
        e.returnValue = '';
      }
    });
    if (doneBtn) {
      doneBtn.addEventListener('click', function () {
        leaveWith(body.dataset.endUrl, {}, body.dataset.homeUrl);
      });
    }
    showNotice();
    field.focus();
  }

  root.InvScan = {
    start: start, write: write, read: read, feedback: feedback, showMessage: showMessage,
    showPanel: showPanel, choose: choose, numberPad: numberPad, askText: askText, esc: esc,
    messages: MESSAGES, labelCode: labelCode, signIn: signIn, printerWaiting: printerWaiting, requestId: requestId, holdLeave: holdLeave, onActivity: onActivity, offerUndo: offerUndo, forgetScan: function (code) { forgetScan(code); }, setFlagSubject: setFlagSubject,
    currentMessage: function () { return msg.textContent; },
    // A station whose start-up writes its own message leads it with this, so the notice stays.
    startNotice: function () { return startNoticeText; }
  };
})(typeof window !== 'undefined' ? window : globalThis);
