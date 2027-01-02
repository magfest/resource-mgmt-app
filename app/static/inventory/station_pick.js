// Pick station: scan an order's kickoff label or one of its totes, then scan items and asset
// tags into the active tote, then Finish picking. The page keeps only the open order's code
// and the active tote's code; every answer redraws the order from the server, so a reload or
// another scanner resumes where the pick stands. All server text goes in with textContent.
(function (root) {
  'use strict';

  var MESSAGES = {
    scanOrder: 'Scan an order label or a tote.',
    scanNext: 'Scan the next order label or a tote.',
    scanTote: 'Scan a tote.',
    scanThings: 'Scan a tote, item or tag.',
    failed: 'That scan failed. Scan it again.',
    padOpen: 'Press OK or Cancel first.',
    finishAnyway: 'Finish anyway',
    keepPicking: 'Keep picking'
  };
  var SHORT_SHOWN = 10;

  // Runs steps one at a time in call order, so a tap during a scan waits for it.
  function createGate() {
    var tail = null;
    return {
      run: function (fn) {
        var result = (tail || Promise.resolve()).then(fn);
        var mine = result.then(function () {}, function () {});
        tail = mine;
        mine.then(function () { if (tail === mine) { tail = null; } });
        return result;
      }
    };
  }

  function lineCount(line) {
    if (line.kind === 'AT_PICKUP') { return 'at pickup'; }
    // A placeholder is never picked, so "not picked" would read as "not picked yet".
    if (line.kind === 'PLACEHOLDER') { return 'nothing to pick'; }
    return line.picked + ' / ' + line.needed;
  }

  // Reserved assets to take, then any reserved asset that has no number to scan yet.
  function takeText(line) {
    var parts = [];
    if (line.take && line.take.length) { parts.push('take ' + line.take.join(', ')); }
    if (line.untagged === 1) { parts.push('1 untagged asset: tag it first'); }
    if (line.untagged > 1) { parts.push(line.untagged + ' untagged assets: tag them first'); }
    return parts.join(' \u00b7 ');
  }

  // Labels, not a question: the empty readout already asks for a number. "Still needed" is
  // the order's own count; "left" reads as stock on hand, which the inventory cannot tell.
  function padLines(prompt, toteCode) {
    return [prompt.item, 'Still needed: ' + prompt.remaining, destination(toteCode)];
  }

  // Names where things go, not the container's kind, so a pallet or bin can take the label.
  function destination(code) { return 'Destination Loc: ' + code; }

  // Matches over_remaining in pick_scan.py, which refuses the same count on the server.
  function overText(left) {
    return 'Only ' + left + ' more needed. Take the extras out.';
  }

  // What Finish left short, so the picker can chase it before the next order.
  function shortRows(short) {
    if (!short || !short.length) { return []; }
    var rows = ['Short:'];
    short.slice(0, SHORT_SHOWN).forEach(function (line) {
      rows.push(line.words + ': ' + line.short + ' short');
    });
    if (short.length > SHORT_SHOWN) { rows.push('and ' + (short.length - SHORT_SHOWN) + ' more'); }
    return rows;
  }

  var pure = {MESSAGES: MESSAGES, createGate: createGate, lineCount: lineCount,
              takeText: takeText, padLines: padLines, overText: overText, shortRows: shortRows};
  if (typeof module !== 'undefined' && module.exports) { module.exports = pure; }
  if (typeof document === 'undefined') { return; }

  var S = root.InvScan;
  var cfg = document.currentScript.dataset;
  var panel = document.getElementById('panel');
  var field = document.getElementById('scan-input');

  var order = null;     // the last order payload the server sent, drawn only
  var pickCode = null;  // the open order's code, or null
  var toteCode = null;  // the active tote's code, or null
  var finished = false; // a Finish just closed the order
  var shortList = [];   // the lines that Finish left short, drawn under the next-order prompt
  var asking = null;    // Finish's question, drawn in place of the order until answered
  var padOpen = false;  // the quantity pad is drawn; a scan now would throw it away
  var gate = createGate();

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

  function refocus() { if (field) { field.focus(); } }

  function fail(text) {
    S.feedback('error');
    S.showMessage(text, 'error');
  }

  // The one instruction on the screen leads the sticky header, so it stays in view while
  // the list scrolls. The team lead orders the work, so the pickup time is not shown.
  function headNode() {
    var head = el('div', 'cnt-head');
    head.appendChild(el('div', 'cnt-step', toteCode ? MESSAGES.scanThings : MESSAGES.scanTote));
    head.appendChild(el('div', 'cnt-title', order.department));
    head.appendChild(el('div', 'cnt-sub', order.public_id));
    if (toteCode) { head.appendChild(el('div', 'cnt-sub', destination(toteCode))); }
    return head;
  }

  function lineNode(line) {
    var row = el('div', 'cnt-row pk-line');
    if (line.kind === 'AT_PICKUP' || line.kind === 'PLACEHOLDER') { row.className += ' pk-pickup'; }
    else if (line.picked >= line.needed) { row.className += ' pk-full'; }
    var top = el('div', 'pk-top');
    top.appendChild(el('span', 'cnt-name', line.words));
    top.appendChild(el('span', 'pk-count', lineCount(line)));
    row.appendChild(top);
    var take = takeText(line);
    if (take) { row.appendChild(el('div', 'cnt-note', take)); }
    return row;
  }

  function render() {
    panel.textContent = '';
    S.setFlagSubject(toteCode ? {code: toteCode, label: 'Tote ' + toteCode} : null);
    var box = el('div', 'cnt');
    if (!order) {
      box.appendChild(el('div', 'cnt-step', finished ? MESSAGES.scanNext : MESSAGES.scanOrder));
      shortRows(finished ? shortList : []).forEach(function (row) {
        box.appendChild(el('div', 'cnt-note', row));
      });
      panel.appendChild(box);
      return;
    }
    box.appendChild(headNode());
    if (asking) {
      box.appendChild(el('div', 'cnt-step', asking));
      box.appendChild(button(MESSAGES.finishAnyway, 'cnt-submit', function () { finish(true); }));
      box.appendChild(button(MESSAGES.keepPicking, 'cnt-cancel', keepPicking));
      panel.appendChild(box);
      return;
    }
    // The server sends Supply lines in category order and TechOps printers last,
    // so a heading draws whenever the group changes.
    var group = null;
    order.lines.forEach(function (line) {
      var next = line.techops ? 'From TechOps request' : (line.category || 'Other');
      if (next !== group) {
        box.appendChild(el('div', 'cnt-section', next));
        group = next;
      }
      box.appendChild(lineNode(line));
    });
    // An answer stored before this field existed can still be replayed.
    var boxes = order.lensrentals || [];
    if (boxes.length) {
      box.appendChild(el('div', 'cnt-section', 'Handed over at pickup'));
      boxes.forEach(function (text) { box.appendChild(el('div', 'cnt-note', text)); });
    }
    var foot = el('div', 'cnt-foot');
    foot.appendChild(button('Finish picking', 'cnt-submit', function () { finish(false); }));
    box.appendChild(foot);
    panel.appendChild(box);
  }

  // Keeps the order and tote the server answered with; a refusal keeps the page as it was.
  function take(answer) {
    order = answer.order;
    pickCode = order ? order.public_id : null;
    toteCode = answer.tote || null;
    finished = false;
    asking = null;
  }

  function offerUndo(name, code) {
    S.offerUndo({kind: 'pick', name: name, code: code, onUndone: refresh});
  }

  // Undo changed the order on the server; the open order's own code redraws it.
  function refresh() {
    if (!pickCode) { return; }
    gate.run(function () {
      return S.write(cfg.scanUrl, {code: pickCode, pick_code: pickCode, tote_code: toteCode})
        .then(function (answer) {
          if (answer.need_name || answer.fatal || !answer.ok) { return; }
          take(answer);
          if (!padOpen) { render(); }
        });
    }).catch(function () { fail(MESSAGES.failed); });
  }

  function askQuantity(prompt) {
    padOpen = true;
    S.numberPad({start: prompt.start, allowAbout: false, lines: padLines(prompt, toteCode)},
      function (answer) {
        // Too many keeps the pad up, so the picker fixes the number without rescanning.
        if (answer && answer.quantity > prompt.remaining) {
          fail(overText(prompt.remaining));
          return;
        }
        padOpen = false;
        if (!answer) { render(); refocus(); return; }
        count(prompt.work_line_id, answer.quantity);
      });
  }

  function count(workLineId, quantity) {
    return gate.run(function () {
      var body = {pick_code: pickCode, tote_code: toteCode, work_line_id: workLineId,
                  quantity: quantity};
      return S.write(cfg.countUrl, body).then(answered);
    }).catch(function () { fail(MESSAGES.failed); });
  }

  // A Finish with nothing picked comes back as a question; only the answer posts again.
  function finish(confirmEmpty) {
    return gate.run(function () {
      if (!pickCode) { return null; }
      var body = {pick_code: pickCode};
      if (confirmEmpty) { body.confirm_empty = true; }
      return S.write(cfg.finishUrl, body).then(function (answer) {
        if (answer.need_name || answer.fatal) { return; }
        if (!answer.ok) { asking = null; fail(answer.message); render(); return; }
        if (answer.confirm) { asking = answer.confirm; render(); return; }
        asking = null;
        shortList = answer.short || [];
        order = null;
        pickCode = null;
        toteCode = null;
        finished = true;
        render();
        S.feedback('ok');
        // Amber when a line is short or a label did not print: a person has more to do.
        S.showMessage(answer.message, answer.warn ? 'warn' : 'ok');
        refocus();
      });
    }).catch(function () { fail(MESSAGES.failed); });
  }

  function keepPicking() {
    asking = null;
    render();
    refocus();
  }

  // Only an answer that wrote something reports ok, so the shell's repeat guard skips a
  // second trigger pull on the same tag but lets a prompt be asked again.
  // code is the scan's; a keyed quantity has none, since its scan asked a question and
  // was never recorded.
  function answered(answer, code) {
    if (answer.need_name || answer.fatal) { return {ok: false}; }
    if (!answer.ok) { fail(answer.message); render(); refocus(); return {ok: false}; }
    take(answer);
    if (answer.prompt) {
      S.showMessage('', 'info');
      askQuantity(answer.prompt);
      return {ok: false};
    }
    render();
    S.feedback('ok');
    S.showMessage(answer.message, 'info');
    refocus();
    if (answer.undo_name) { offerUndo(answer.undo_name, code); }
    return {ok: !!(answer.undo_name || answer.added)};
  }

  function onScan(code) {
    if (padOpen) {
      fail(MESSAGES.padOpen);
      return Promise.resolve({ok: false});
    }
    return gate.run(function () {
      return S.write(cfg.scanUrl, {code: code, pick_code: pickCode, tote_code: toteCode})
        .then(function (answer) { return answered(answer, code); });
    }).catch(function () {
      fail(MESSAGES.failed);
      return {ok: false};
    });
  }

  // The server remembers this scanner's open order, so a timeout or a switch back to the
  // same person picks up where they left off. Runs in the gate, ahead of any first scan.
  function resume() {
    return gate.run(function () {
      return S.write(cfg.resumeUrl, {}).then(function (answer) {
        if (answer.need_name || answer.fatal || !answer.ok) { return; }
        if (answer.order) { take(answer); render(); }
        if (answer.message) {
          var notice = S.startNotice();
          S.showMessage(notice ? notice + ' ' + answer.message : answer.message, 'info');
        }
      });
    }).catch(function () {});
  }

  S.start({station: 'PICK', onScan: onScan});
  render();
  resume();
})(typeof window !== 'undefined' ? window : globalThis);
