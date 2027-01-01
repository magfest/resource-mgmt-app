// Receive station: set up once, then scan each asset. An owned asset gets a label every time;
// a rental gets one only when the person asks, or when it has no number to scan. A LensRentals
// box is received by its shipping label alone; the label says which order it belongs to.
// The scan order is chosen at setup because tags have no format; the app cannot tell a tag
// from a serial by reading it. All text from the server or from people goes in with textContent.
(function (root) {
  'use strict';

  var MAX_SERIAL = 64;  // the label prints at most 64 characters and must never cut a serial
  var STEPS = {BOTH: ['tag', 'serial'], TAG: ['tag'], SERIAL: ['serial']};
  var OWNED = 'OWNED';
  var RENTAL = 'RENTAL';
  var BOXES = 'LENSRENTALS';
  var TAG_NAME = {OWNED: 'asset tag', RENTAL: 'vendor tag'};
  var MODE_TEXT = {BOTH: 'Asset tag, then serial', TAG: 'Asset tag only', SERIAL: 'Serial only'};
  var MESSAGES = {
    notStarted: 'Press Start scanning first.',
    needItem: 'Choose an item first.',
    stillSaving: 'Still saving. Try again in a moment.',
    needRental: 'Choose a rental first.',
    noRentals: 'No open rentals. An inventory admin adds them on the Rentals page.',
    needsLabel: 'No tag or serial. It needs a label.',
    shared: 'Another asset has this number too. Print a label.',
    noItems: 'No serialized item matches that.',
    cancelled: 'Not saved.',
    serialLong: 'That serial is longer than ' + MAX_SERIAL + ' characters. It cannot print whole.'
  };

  function sameCode(a, b) {
    return String(a).trim().toUpperCase() === String(b).trim().toUpperCase();
  }

  // The numbers for one asset. scan() and skip() return {kind: 'hold'}, {kind: 'refuse', message},
  // or {kind: 'submit', payload: {tag, serial}}. A skipped step sends no value; the server
  // gives every asset an A or R code, so a missing tag leaves the asset with that number alone.
  function createLoop(mode, source) {
    var tagName = TAG_NAME[source] || TAG_NAME.OWNED;
    var steps = STEPS[mode] || STEPS.BOTH;
    var index = 0;
    var held = {tag: null, serial: null};

    function advance(step, value) {
      held[step] = value;
      index += 1;
      if (index < steps.length) { return {kind: 'hold'}; }
      return {kind: 'submit', payload: {tag: held.tag, serial: held.serial}};
    }
    return {
      step: function () { return steps[index]; },
      prompt: function () { return 'Scan the ' + (steps[index] === 'tag' ? tagName.toUpperCase() : 'SERIAL'); },
      skipText: function () { return 'Skip ' + (steps[index] === 'tag' ? tagName : 'serial'); },
      held: function () { return {tag: held.tag, serial: held.serial}; },
      scan: function (code) {
        var step = steps[index];
        if (step === 'serial' && held.tag && sameCode(held.tag, code)) {
          return {kind: 'refuse', message: 'That is the same number as the ' + tagName + '. Scan the SERIAL.'};
        }
        if (step === 'serial' && String(code).trim().length > MAX_SERIAL) {
          return {kind: 'refuse', message: MESSAGES.serialLong};
        }
        return advance(step, code);
      },
      skip: function () { return advance(steps[index], null); },
      // Back to the last step with the earlier numbers kept.
      redo: function () { index = steps.length - 1; held[steps[index]] = null; },
      reset: function () { index = 0; held = {tag: null, serial: null}; }
    };
  }

  function progress(done, target) {
    if (!target) { return {text: done + ' done', over: false}; }
    return {text: done + ' of ' + target, over: done > target};
  }

  // Runs steps one at a time in call order. A step that starts while another is running waits
  // for it, so a scan during a submit applies to the next unit and is never dropped.
  function createGate() {
    var tail = null;
    return {
      busy: function () { return tail !== null; },
      run: function (fn) {
        var result = (tail || Promise.resolve()).then(fn);
        var mine = result.then(function () {}, function () {}).then(function () {
          if (tail === mine) { tail = null; }
        });
        tail = mine;
        // The gate is free again by the time the caller hears back.
        return mine.then(function () { return result; });
      }
    };
  }

  var pure = {createLoop: createLoop, createGate: createGate, progress: progress,
              MESSAGES: MESSAGES, MAX_SERIAL: MAX_SERIAL};
  if (typeof module !== 'undefined' && module.exports) { module.exports = pure; }
  if (typeof document === 'undefined') { return; }

  var S = root.InvScan;
  var cfg = document.currentScript.dataset;
  var panel = document.getElementById('panel');
  var field = document.getElementById('scan-input');

  // `line` is the rental line being received, as the server listed it, with its live count.
  var setup = {source: OWNED, line: null, item: null, mode: 'BOTH', location: null, target: null,
               bulk: true};
  var running = false;     // the scan loop is showing; false while setup is
  var locating = false;    // setup is waiting for a container scan
  var loop = createLoop(setup.mode);
  var done = 0;
  // The asset received last: {unit_id, code, line, scanned}. `line` is a rental line's id and
  // `scanned` the code that saved it.
  // A LensRentals box is {box_id, code, scanned} instead.
  var last = null;
  var shownBox = null;     // the box received last, shown until a scan fails or is undone
  var note = null;         // {code, text, waiting} outcome shown above the buttons
  var already = null;      // the answer's `already` while the Already received screen shows
  var unnumbered = false;  // the No tag or serial screen shows
  // One request id for a piece with no number, kept until something saves. If a reply is lost
  // and the person cancels, tapping again repeats the request and cannot make a second asset.
  var unnumberedId = null;
  var scanned = null;      // the code being handled
  var busy = false;        // a Reprint or Undo is in flight
  var gate = createGate(); // scans and Skip run through it, one at a time

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text != null) { node.textContent = text; }
    return node;
  }

  function button(label, className, onClick) {
    var b = el('button', className, label);
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }

  function refocus() { field.focus(); }

  function isRental() { return setup.source === RENTAL; }
  function isBoxes() { return setup.source === BOXES; }

  // Whose box it is comes first and largest, since that decides where it is set down.
  function boxNodes(parent, found) {
    parent.appendChild(el('div', 'rcv-title', found.department));
    parent.appendChild(el('div', 'rcv-sub', 'LensRentals ' + found.order_number));
    parent.appendChild(el('div', 'rcv-step', 'Box ' + found.box_number +
      (found.box_number <= found.total ? ' of ' + found.total : '')));
    parent.appendChild(el('div', 'rcv-progress', found.received + ' of ' + found.total + ' here'));
  }

  function orderName(line) {
    return line.vendor + (line.reference ? ', order ' + line.reference : '');
  }

  function lineName(line) {
    return orderName(line) + ': ' + line.item + (line.model ? ', ' + line.model : '');
  }

  function progressNode() {
    var count = isRental() ? setup.line.received : done;
    var target = isRental() ? setup.line.expected : setup.target;
    var p = progress(count, target);
    var node = el('div', 'rcv-progress' + (p.over ? ' over' : ''), p.text);
    if (p.over) { node.appendChild(el('span', 'rcv-flag', isRental() ? ' more than expected' : ' over the target')); }
    if (!target) { return node; }
    var wrap = el('div');
    var bar = el('div', 'rcv-bar' + (p.over ? ' over' : ''));
    var fill = el('i');
    fill.style.width = Math.min(100, Math.round(count / target * 100)) + '%';
    bar.appendChild(fill);
    wrap.appendChild(node);
    wrap.appendChild(bar);
    return wrap;
  }

  function summary() {
    var parts = [isRental() ? lineName(setup.line) : setup.item ? setup.item.name : ''];
    if (setup.location) { parts.push(setup.location.code); }
    return parts.filter(Boolean).join(' · ');
  }

  function noteNode() {
    var box = el('div', 'rcv-note');
    if (!note) { return box; }
    box.appendChild(el('div', 'rcv-note-line', note.text));
    if (note.warning) { box.appendChild(el('div', 'rcv-wait', note.warning)); }
    if (note.waiting) {
      box.appendChild(el('div', 'rcv-wait', 'Waiting for printer'));
      if (note.code) {
        box.appendChild(el('div', 'rcv-sub', 'The print station has not picked up ' + note.code));
      }
    }
    return box;
  }

  function footer() {
    var row = el('div', 'rcv-foot');
    // What a box screen's Undo takes back may be off the screen by now, so the button names it.
    var named = last && (last.box_id || isBoxes());
    var undo = button(named ? 'Undo ' + last.code : 'Undo last', 'rcv-small', undoLast);
    undo.disabled = !last;
    // A box keeps its shipping label, so there is nothing to print for one.
    if (!isBoxes() && !(last && last.box_id)) {
      var rented = last ? last.line : isRental();
      var reprint = button(rented ? 'Print label' : 'Reprint last', 'rcv-small', reprintLast);
      reprint.disabled = !last;
      row.appendChild(reprint);
    }
    row.appendChild(undo);
    return row;
  }

  function render() {
    // Setup offers nothing to flag; only the scanning loop does.
    S.setFlagSubject(running && last && last.unit_id ? {unitId: last.unit_id, label: last.code} : null);
    if (running) { renderLoop(); } else { renderSetup(); }
  }

  function renderLoop() {
    panel.textContent = '';
    var box = el('div', 'rcv');
    if (isBoxes()) {
      renderBoxes(box);
      panel.appendChild(box);
      return;
    }
    if (already) {
      box.appendChild(el('div', 'rcv-head', summary()));
      box.appendChild(progressNode());
      box.appendChild(el('div', 'rcv-step bad', 'Already received'));
      box.appendChild(el('div', 'rcv-sub', 'This is ' + (already.code || 'an asset with no number yet') +
        (already.item_name ? ', ' + already.item_name : '')));
      box.appendChild(el('div', 'rcv-sub', 'Nothing was created'));
      // A scan clears `already` while this screen shows; the button keeps its own copy.
      var shown = already;
      var words = isRental() ? 'Print label' : shown.code ? 'Reprint ' + shown.code : 'Reprint label';
      box.appendChild(button(words, 'rcv-big', function () {
        reprint(shown.unit_id, shown.code);
      }));
      box.appendChild(button('Keep scanning', 'rcv-big', function () {
        already = null;
        S.showMessage('', 'info');
        render();
        refocus();
      }));
      panel.appendChild(box);
      return;
    }
    if (unnumbered) {
      box.appendChild(el('div', 'rcv-head', summary()));
      box.appendChild(progressNode());
      box.appendChild(el('div', 'rcv-step', MESSAGES.needsLabel));
      box.appendChild(button('Receive and print label', 'rcv-big', receiveUnnumbered));
      box.appendChild(button('Go back', 'rcv-big', function () {
        if (gate.busy()) { return; }
        unnumbered = false;
        render();
        refocus();
      }));
      panel.appendChild(box);
      return;
    }
    box.appendChild(el('div', 'rcv-head', summary()));
    box.appendChild(progressNode());
    box.appendChild(noteNode());
    box.appendChild(el('div', 'rcv-step', loop.prompt()));
    var held = loop.held();
    if (held.tag) { box.appendChild(el('div', 'rcv-held', (isRental() ? 'Vendor tag: ' : 'Asset tag: ') + held.tag + ' ✓')); }
    box.appendChild(button(loop.skipText(), 'rcv-skip', skip));
    box.appendChild(footer());
    box.appendChild(changeSetup());
    panel.appendChild(box);
  }

  function renderBoxes(box) {
    if (already) {
      box.appendChild(el('div', 'rcv-step bad', 'Already received'));
      boxNodes(box, already);
      box.appendChild(el('div', 'rcv-sub', 'Nothing was changed'));
      box.appendChild(button('Keep scanning', 'rcv-big', function () {
        already = null;
        S.showMessage('', 'info');
        render();
        refocus();
      }));
      return;
    }
    box.appendChild(el('div', shownBox ? 'rcv-sub' : 'rcv-step', 'Scan the SHIPPING LABEL'));
    if (shownBox) { boxNodes(box, shownBox); }
    box.appendChild(noteNode());
    box.appendChild(footer());
    box.appendChild(changeSetup());
  }

  function changeSetup() {
    return button('Change setup', 'rcv-link', function () {
      if (gate.busy()) {
        S.showMessage(MESSAGES.stillSaving, 'info');
        return;
      }
      running = false;
      already = null;
      loop.reset();
      render();
    });
  }

  function row(label, value, onClick, extra) {
    var wrap = el('div', 'rcv-row');
    wrap.appendChild(el('div', 'rcv-label', label));
    wrap.appendChild(button(value, 'rcv-pick', onClick));
    if (extra) { wrap.appendChild(extra); }
    return wrap;
  }

  function renderSetup() {
    panel.textContent = '';
    var box = el('div', 'rcv');
    box.appendChild(el('div', 'rcv-title', isBoxes() ? 'Receive LensRentals boxes'
      : isRental() ? 'Receive rentals' : 'Receive owned assets'));
    if (!isBoxes() && (isRental() ? setup.line : done > 0)) { box.appendChild(progressNode()); }
    box.appendChild(noteNode());
    box.appendChild(sourceNode());
    if (isRental()) {
      box.appendChild(row('Rental', setup.line ? lineName(setup.line) : 'Choose rental', chooseLine));
      box.appendChild(locationNode());
    } else if (!isBoxes()) {
      renderOwnedSetup(box);
    }
    box.appendChild(button('Start scanning', 'rcv-go', start));
    box.appendChild(footer());
    panel.appendChild(box);
  }

  function sourceNode() {
    var wrap = el('div', 'rcv-row');
    wrap.appendChild(el('div', 'rcv-label', 'What you are receiving'));
    [[OWNED, 'Owned'], [RENTAL, 'Rental'], [BOXES, 'LensRentals']].forEach(function (opt) {
      var on = setup.source === opt[0];
      var b = button(opt[1], 'rcv-pick' + (on ? ' on' : ''), function () {
        setup.source = opt[0];
        locating = false;
        S.showMessage('', 'info');
        renderSetup();
      });
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
      wrap.appendChild(b);
    });
    return wrap;
  }

  function renderOwnedSetup(box) {
    box.appendChild(row('Item', setup.item ? setup.item.name : 'Choose item', chooseItem));
    var modes = el('div', 'rcv-row');
    modes.appendChild(el('div', 'rcv-label', 'Scan for each asset'));
    Object.keys(MODE_TEXT).forEach(function (mode) {
      var b = button(MODE_TEXT[mode], 'rcv-pick' + (setup.mode === mode ? ' on' : ''), function () {
        setup.mode = mode;
        renderSetup();
      });
      b.setAttribute('aria-pressed', setup.mode === mode ? 'true' : 'false');
      modes.appendChild(b);
    });
    box.appendChild(modes);
    box.appendChild(locationNode());
    var tgtExtra = setup.target ? button('Clear target', 'rcv-link', function () {
      setup.target = null;
      renderSetup();
    }) : null;
    box.appendChild(row('Target count (optional)', setup.target ? String(setup.target) : 'No target',
      function () {
        S.numberPad({}, function (result) {
          if (result) { setup.target = result.quantity; }
          renderSetup();
        });
      }, tgtExtra));
    var style = el('div', 'rcv-row');
    style.appendChild(el('div', 'rcv-label', 'After each label'));
    [[true, 'Keep scanning'], [false, 'Back to setup']].forEach(function (opt) {
      var b = button(opt[1], 'rcv-pick' + (setup.bulk === opt[0] ? ' on' : ''), function () {
        setup.bulk = opt[0];
        renderSetup();
      });
      b.setAttribute('aria-pressed', setup.bulk === opt[0] ? 'true' : 'false');
      style.appendChild(b);
    });
    box.appendChild(style);
  }

  function locationNode() {
    var locText = locating ? 'Scan where it\'s going'
      : setup.location ? setup.location.code + (setup.location.name ? ' ' + setup.location.name : '')
      : 'Not set';
    var locExtra = null;
    if (locating || setup.location) {
      locExtra = button(locating ? 'Cancel' : 'Clear', 'rcv-link', function () {
        // Cancel abandons the re-scan; only Clear drops the one already set.
        if (!locating) { setup.location = null; }
        locating = false;
        renderSetup();
      });
    }
    return row('Where it\'s going (optional)', locText, function () {
      locating = true;
      S.showMessage('', 'info');
      renderSetup();
    }, locExtra);
  }

  function scanMode() { return isRental() ? setup.line.scan_mode : setup.mode; }

  function start() {
    if (!isBoxes() && (isRental() ? !setup.line : !setup.item)) {
      S.feedback('error');
      S.showMessage(isRental() ? MESSAGES.needRental : MESSAGES.needItem, 'error');
      return;
    }
    S.showMessage('', 'info');
    locating = false;
    running = true;
    already = null;
    unnumbered = false;
    unnumberedId = null;
    note = null;
    shownBox = null;
    loop = createLoop(scanMode(), setup.source);
    render();
    refocus();
  }

  function chooseItem() {
    S.askText('Item: part of the name', function (text) {
      if (text === null) { renderSetup(); refocus(); return; }
      S.read(cfg.itemsUrl, {q: text}).then(function (answer) {
        if (answer.need_name) { return; }
        if (!answer.ok) {
          S.feedback('error');
          S.showMessage(answer.message, 'error');
          renderSetup();
          return;
        }
        if (!answer.items.length) {
          S.feedback('error');
          S.showMessage(MESSAGES.noItems, 'error');
          renderSetup();
          return;
        }
        S.showMessage('', 'info');
        S.choose(answer.items.map(function (item) { return {label: item.name, value: item}; }),
          function (item) {
            // The count and target belong to one item; a new item starts both over.
            if (!setup.item || setup.item.id !== item.id) { done = 0; setup.target = null; }
            setup.item = item;
            renderSetup();
            refocus();
          },
          'Up to 20 shown. Search again to narrow.');
        panel.appendChild(button('Back', 'choice', function () { renderSetup(); refocus(); }));
        refocus();
      });
    });
  }

  function chooseLine() {
    S.read(cfg.rentalLinesUrl, {}).then(function (answer) {
      if (answer.need_name) { return; }
      if (!answer.ok || !answer.lines.length) {
        S.feedback('error');
        S.showMessage(answer.ok ? MESSAGES.noRentals : answer.message, 'error');
        return;
      }
      S.showMessage('', 'info');
      S.choose(answer.lines.map(function (line) {
        return {label: lineName(line) + ' (' + progress(line.received, line.expected).text + ')',
                value: line};
      }), function (line) {
        setup.line = line;
        renderSetup();
        refocus();
      });
      panel.appendChild(button('Back', 'choice', function () { renderSetup(); refocus(); }));
      refocus();
    });
  }

  function setupScan(code) {
    if (!locating) {
      S.feedback('error');
      S.showMessage(MESSAGES.notStarted, 'error');
      return Promise.resolve({ok: false});
    }
    return S.read(cfg.locationUrl, {code: code}).then(function (answer) {
      if (answer.need_name) { return {ok: false}; }
      if (!answer.ok) {
        S.feedback('error');
        S.showMessage(answer.message, 'error');
        return {ok: false};
      }
      S.feedback('ok');
      S.showMessage('', 'info');
      setup.location = {code: answer.code, name: answer.name};
      locating = false;
      renderSetup();
      return {ok: false};
    });
  }

  // Skip does nothing while a scan or submit is in flight; a second tap must not skip the next step.
  function skip() {
    if (gate.busy()) { return; }
    scanned = null;
    gate.run(function () { return handleStep(loop.skip()); });
    refocus();
  }

  function showAlready(found) {
    already = found;
    S.feedback('error');
    S.showMessage('Already received', 'error');
    render();
  }

  function handleStep(act) {
    if (act.kind === 'refuse') {
      S.feedback('error');
      S.showMessage(act.message, 'error');
      return Promise.resolve({ok: false});
    }
    S.showMessage('', 'info');
    if (act.kind === 'hold') {
      S.feedback('ok');
      render();
      return Promise.resolve({ok: false});
    }
    if (isRental() && !act.payload.tag && !act.payload.serial) {
      loop.reset();
      unnumbered = true;
      unnumberedId = unnumberedId || S.requestId();
      render();
      return Promise.resolve({ok: false});
    }
    return submit(act.payload, false);
  }

  function receiveUnnumbered() {
    if (gate.busy()) { return; }
    gate.run(function () { return submit({tag: null, serial: null}, true); });
    refocus();
  }

  // Records a received rental. A label that did not print is not mentioned.
  function rentalReceived(answer) {
    setup.line.received = answer.received;
    setup.line.expected = answer.expected;
    last = {unit_id: answer.unit_id, code: answer.code, line: setup.line.id, scanned: scanned};
    unnumberedId = null;
    var waiting = !!answer.label && S.printerWaiting(answer.label);
    note = {code: answer.code, waiting: waiting,
            text: answer.label ? answer.code + (waiting ? ' is queued' : ' sent to printer')
              : 'Last: ' + [answer.code, answer.tag, answer.serial].filter(Boolean).join(', '),
            warning: answer.shared ? MESSAGES.shared : null};
  }

  function submit(payload, printLabel) {
    var body = {tag: payload.tag, serial: payload.serial,
                container_code: setup.location ? setup.location.code : null};
    if (isRental()) {
      body.line_id = setup.line.id;
      body.print_label = printLabel;
    } else {
      body.item_id = setup.item.id;
    }
    var url = isRental() ? cfg.rentalReceiveUrl : cfg.receiveUrl;
    return S.write(url, body, printLabel ? unnumberedId : null).then(function (answer) {
      var refused = !answer.ok && !answer.already && !answer.need_name && !answer.fatal;
      // A refused serial keeps the vendor tag, so the person can scan or skip the serial alone.
      if (isRental() && refused && payload.tag && payload.serial) { loop.redo(); } else { loop.reset(); }
      if (answer.need_name || answer.fatal) { return {ok: false}; }
      if (answer.ok && isRental()) {
        rentalReceived(answer);
        already = null;
        unnumbered = false;
        S.feedback('ok');
        render();
        return {ok: true};
      }
      if (answer.ok) {
        done += 1;
        last = {unit_id: answer.unit_id, code: answer.code, scanned: scanned};
        var waiting = S.printerWaiting(answer);
        note = {code: answer.code, waiting: waiting,
                text: waiting ? answer.code + ' is queued' : answer.code + ' sent to printer'};
        already = null;
        S.feedback('ok');
        if (!setup.bulk) { running = false; }
        render();
        return {ok: true};
      }
      if (answer.already) {
        showAlready(answer.already);
        return {ok: false};
      }
      S.feedback('error');
      S.showMessage(answer.message, 'error');
      render();
      return {ok: false};
    });
  }

  // A refused scan clears the last box, so its department is not read as the refused box's.
  function submitBox(code) {
    return S.write(cfg.lrReceiveUrl, {code: code}).then(function (answer) {
      if (answer.need_name || answer.fatal) { return {ok: false}; }
      note = null;
      shownBox = answer.ok ? answer : null;
      if (answer.ok) {
        last = {box_id: answer.box_id, scanned: code,
                code: 'box ' + answer.box_number + ', order ' + answer.order_number};
        S.feedback('ok');
        S.showMessage('', 'info');
        render();
        return {ok: true};
      }
      if (answer.already) {
        showAlready(answer.already);
        return {ok: false};
      }
      S.feedback('error');
      S.showMessage(answer.message, 'error');
      render();
      return {ok: false};
    });
  }

  // In BOTH mode the server checks the tag before it is held, so a bad tag is refused at the
  // tag step. If the check cannot reach the server the tag is held and receive decides.
  function scanStep(code) {
    if (scanMode() !== 'BOTH' || loop.step() !== 'tag') { return handleStep(loop.scan(code)); }
    var check = isRental()
      ? S.read(cfg.rentalCheckUrl, {line_id: setup.line.id, step: 'tag', code: code})
      : S.read(cfg.checkTagUrl, {tag: code});
    return check.then(function (answer) {
      if (answer.need_name || answer.fatal) { return {ok: false}; }
      if (answer.ok || answer.message === S.messages.offline) {
        return handleStep(loop.scan(code));
      }
      if (answer.already) {
        showAlready(answer.already);
        return {ok: false};
      }
      S.feedback('error');
      S.showMessage(answer.message, 'error');
      render();
      return {ok: false};
    });
  }

  function onScan(code) {
    return gate.run(function () {
      scanned = code;
      if (!running) { return setupScan(code); }
      already = null;
      unnumbered = false;
      return isBoxes() ? submitBox(code) : scanStep(code);
    });
  }

  // Reprint and Undo run one at a time; a second tap while one is in flight does nothing.
  function guarded(path, payload, onOk) {
    if (busy) { return; }
    busy = true;
    S.write(path, payload).then(function (answer) {
      busy = false;
      if (answer.need_name || answer.fatal) { return; }
      if (answer.ok) { onOk(answer); return; }
      S.feedback('error');
      S.showMessage(answer.message, 'error');
    });
  }

  function reprint(unitId, code) {
    guarded(cfg.reprintUrl, {unit_id: unitId}, function (answer) {
      var waiting = S.printerWaiting(answer);
      note = {code: answer.code, waiting: waiting, text: (isRental() ? 'Printing ' : 'Reprinting ') + (code || answer.code || 'label')};
      already = null;
      S.feedback('ok');
      S.showMessage('', 'info');
      render();
      refocus();
    });
  }

  function reprintLast() {
    if (last) { reprint(last.unit_id, last.code); }
  }

  // A scan can be saved while an undo is on its way, so the undone thing is held here and
  // `last` is cleared only if it is still that one.
  function undoLast() {
    var undone = last;
    if (!undone) { return; }
    if (undone.box_id) { undoBox(undone); return; }
    guarded(cfg.undoUrl, {unit_id: undone.unit_id}, function (answer) {
      if (undone.line) {
        // Choosing a rental again fetches a new copy of its line, so match by id.
        if (setup.line && setup.line.id === undone.line) { setup.line.received = answer.received; }
      } else {
        done = Math.max(0, done - 1);
      }
      afterUndo(undone, (undone.code + ' undone. ' + answer.message).trim());
    });
  }

  function undoBox(undone) {
    guarded(cfg.lrUndoUrl, {box_id: undone.box_id}, function (answer) {
      if (shownBox && shownBox.order_number === answer.order_number) {
        shownBox.received = answer.received;
      }
      afterUndo(undone, 'Undone: ' + undone.code + '. ' + answer.department +
                        ' has ' + answer.received + ' of ' + answer.total + ' here.');
    });
  }

  function afterUndo(undone, text) {
    note = {code: null, waiting: false, text: text};
    if (undone.scanned) { S.forgetScan(undone.scanned); }
    if (last === undone) {
      last = null;
      shownBox = null;
    }
    S.feedback('ok');
    S.showMessage('', 'info');
    render();
    refocus();
  }

  S.start({station: 'RECEIVE', onScan: onScan});
  renderSetup();
})(typeof window !== 'undefined' ? window : globalThis);
