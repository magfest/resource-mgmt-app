"""Pick scanner screen: the page route and the station script on a stub DOM under node."""
import os
import shutil
import subprocess

import pytest

from app import db
from app.inventory.shifts import start_shift
from app.models import InvDevice
from tests.inventory.helpers import enrolled_client, login

STATIC = os.path.join(os.path.dirname(__file__), "..", "..", "app", "static", "inventory")
SCRIPT = os.path.abspath(os.path.join(STATIC, "station_pick.js"))


def test_pick_device_lands_on_the_pick_page(client, alloc):
    enrolled_client(client, station_code="PICK")
    assert "/scan/who" in client.get("/inv/scan/pick").headers["Location"]
    start_shift(InvDevice.query.one(), "test:operator")
    db.session.commit()
    assert client.get("/inv/scan/").headers["Location"].endswith("/inv/scan/pick")
    page = client.get("/inv/scan/pick")
    assert page.status_code == 200 and b"station_pick.js" in page.data and b"nonce=" in page.data
    for name in (b"data-scan-url", b"data-count-url", b"data-finish-url"):
        assert name in page.data


def test_undo_sits_directly_under_the_message(client, alloc):
    start_shift(enrolled_client(client, station_code="PICK"), "test:operator")
    db.session.commit()
    page = client.get("/inv/scan/pick").data.decode()
    msg, undo = page.index('id="msg"'), page.index('id="undo-slot"')
    assert msg < undo < page.index('id="not-saved"') < page.index('id="panel"')
    between = page[page.index("</p>", msg) + len("</p>"):page.rindex("<", 0, undo)]
    assert between.strip() == "", "nothing sits between the message and Undo"


def test_another_station_is_sent_away(client, alloc):
    enrolled_client(client, station_code="COUNT")
    start_shift(InvDevice.query.one(), "test:operator")
    db.session.commit()
    response = client.get("/inv/scan/pick")
    assert response.status_code == 302 and response.headers["Location"].endswith("/inv/scan/")


def test_a_signed_in_operator_may_open_the_page(client, alloc):
    login(client, "test:operator")
    assert client.get("/inv/scan/pick").status_code == 200


FLOW = r"""
const assert = require('assert');
const fs = require('fs');
function Node(tag) {
  this.tag = tag; this.children = []; this.className = ''; this.handlers = {}; this._text = '';
}
Node.prototype = {
  get textContent() { return this._text; },
  set textContent(v) { this._text = v; if (v === '') { this.children = []; } },
  appendChild(c) { this.children.push(c); return c; },
  insertBefore(c) { this.children.unshift(c); return c; },
  get firstChild() { return this.children[0] || null; },
  addEventListener(t, f) { this.handlers[t] = f; },
  setAttribute() {}, focus() {}
};
function all(n, out) { out.push(n); n.children.forEach((c) => all(c, out)); return out; }
function texts(n) { return all(n, []).map((x) => x._text); }
function find(n, label) { return all(n, []).find((x) => x.tag === 'button' && x._text === label); }
const panel = new Node('div');
globalThis.document = {
  currentScript: {dataset: {scanUrl: '/scan', countUrl: '/count', finishUrl: '/finish',
                            resumeUrl: '/resume'}},
  getElementById: (id) => id === 'panel' ? panel : new Node('input'),
  createElement: (t) => new Node(t)
};
const writes = [];
const undos = [];
let held = false;
let onScan;
let padOpts = null;
let padCb = null;
let lastMsg = '';
let lastTone = '';
globalThis.InvScan = {
  start: (cfg) => { onScan = cfg.onScan; },
  holdLeave: () => { held = true; }, onActivity: () => {},
  offerUndo: (spec) => undos.push(spec),
  setFlagSubject: () => {}, feedback() {}, showMessage(text, tone) { lastMsg = text; lastTone = tone; },
  startNotice: () => globalThis.NOTICE || '',
  numberPad: (opts, cb) => { padOpts = opts; padCb = cb; },
  write: (path, body) => new Promise((resolve) => writes.push({path, body, resolve}))
};
const tick = () => new Promise((r) => setTimeout(r, 0));
require(process.env.PICK_JS);

const ORDER = {public_id: 'TST27-ALPHA-SUP-1', department: 'Alpha Team', pickup: null,
  state: 'IN_PROGRESS', lines: [{words: 'Wipes', needed: 3, picked: 0, kind: 'COUNTED',
  take: [], category: 'Cleaning'}, {words: 'Mop', needed: 1, picked: 0, kind: 'COUNTED',
  take: [], category: 'Cleaning'}, {words: 'Blue Pen', needed: 40, picked: 15, kind: 'COUNTED',
  take: [], category: 'Paper'}, {words: 'Whiteboard', needed: 1, picked: 0, kind: 'AT_PICKUP',
  take: [], category: 'Paper'}, {words: 'Printer · Room 301', needed: 1, picked: 0,
  kind: 'ASSET', take: ['U-00412'], techops: true, category: null}]};

(async () => {
  await tick();
  const boot = writes.shift();
  assert.equal(boot.path, '/resume', 'start-up asks for the open order once');
  boot.resolve({ok: true, order: null, tote: null, message: null});
  await tick();
  let p = onScan('TST27-ALPHA-SUP-1');
  await tick();
  assert.deepEqual(writes[0].body, {code: 'TST27-ALPHA-SUP-1', pick_code: null, tote_code: null});
  writes[0].resolve({ok: true, message: 'open', order: ORDER, tote: null});
  await p;
  const opened = texts(panel);
  assert.equal(opened.filter((t) => t === 'Scan a tote.').length, 1, 'the instruction shows once');
  const head = all(panel, []).find((x) => x.className === 'cnt-head');
  assert.deepEqual(head.children.map((x) => x._text),
    ['Scan a tote.', 'Alpha Team', 'TST27-ALPHA-SUP-1'],
    'the instruction leads, then the department, then the code; no pickup time');
  const foot = all(panel, []).find((x) => x.className === 'cnt-foot');
  assert.deepEqual(foot.children.map((x) => x._text), ['Finish picking'],
    'the footer holds only the Finish button');
  assert.ok(texts(panel).includes('15 / 40') && texts(panel).includes('at pickup'));
  const shown = texts(panel);
  assert.ok(shown.indexOf('From TechOps request') === shown.indexOf('Printer · Room 301') - 3,
    'the heading sits just above the printer row');
  assert.ok(shown.includes('take U-00412'));
  const heads = all(panel, []).filter((x) => x.className === 'cnt-section').map((x) => x._text);
  assert.deepEqual(heads, ['Cleaning', 'Paper', 'From TechOps request'],
    'each category heading draws once, before its lines');
  assert.ok(shown.indexOf('Cleaning') < shown.indexOf('Wipes')
    && shown.indexOf('Mop') < shown.indexOf('Paper')
    && shown.indexOf('Paper') < shown.indexOf('Blue Pen'));

  p = onScan('C-0050');
  await tick();
  assert.deepEqual(writes[1].body,
    {code: 'C-0050', pick_code: 'TST27-ALPHA-SUP-1', tote_code: null});
  writes[1].resolve({ok: true, message: 'added', order: ORDER, tote: 'C-0050', added: true});
  assert.deepEqual(await p, {ok: true});
  assert.deepEqual(all(panel, []).find((x) => x.className === 'cnt-head').children.map((x) => x._text),
    ['Scan a tote, item or tag.', 'Alpha Team', 'TST27-ALPHA-SUP-1', 'Destination Loc: C-0050']);
  assert.ok(!texts(panel).includes('Scan a tote.'));

  p = onScan('PEN-123');
  await tick();
  writes[2].resolve({ok: true, message: 'How many?', order: ORDER, tote: 'C-0050',
    prompt: {work_line_id: 7, item: 'Blue Pen', needed: 40, picked: 15, remaining: 25}});
  assert.deepEqual(await p, {ok: false});
  assert.equal(padOpts.start, null, 'a count over 5 opens empty');
  assert.deepEqual(padOpts.lines, ['Blue Pen', 'Still needed: 25', 'Destination Loc: C-0050']);
  const before = writes.length;
  assert.deepEqual(await onScan('PEN-999'), {ok: false});
  assert.equal(writes.length, before, 'a scan while the pad is open posts nothing');
  assert.equal(lastMsg, 'Press OK or Cancel first.');
  padCb({quantity: 30, entered: 30, packs: false, about: false});
  await tick();
  assert.equal(writes.length, before, 'too many posts nothing');
  assert.equal(lastMsg, 'Only 25 more needed. Take the extras out.');
  assert.deepEqual(await onScan('PEN-999'), {ok: false}, 'the pad is still open');
  padCb({quantity: 25, entered: 25, packs: false, about: false});
  await tick();
  assert.equal(writes[3].path, '/count');
  assert.deepEqual(writes[3].body, {pick_code: 'TST27-ALPHA-SUP-1', tote_code: 'C-0050',
    work_line_id: 7, quantity: 25});
  writes[3].resolve({ok: true, message: '25 in', order: ORDER, tote: 'C-0050',
    undo_name: '25 Blue Pen'});
  await tick();
  assert.equal(undos.length, 1);
  assert.equal(undos[0].kind, 'pick');
  assert.equal(undos[0].name, '25 Blue Pen');

  find(panel, 'Finish picking').handlers.click();
  await tick();
  assert.deepEqual(writes[4].body, {pick_code: 'TST27-ALPHA-SUP-1'});
  const ASK = 'Nothing picked. Finish anyway?';
  writes[4].resolve({ok: true, confirm: ASK, order: ORDER, tote: null});
  await tick();
  assert.ok(texts(panel).includes(ASK) && find(panel, 'Finish anyway'));
  assert.ok(!texts(panel).includes('Wipes'), 'the question replaces the order');
  find(panel, 'Keep picking').handlers.click();
  assert.ok(texts(panel).includes('Wipes') && texts(panel).includes('Destination Loc: C-0050'),
    'Keep picking redraws the order with its tote');
  assert.equal(writes.length, 5, 'Keep picking posts nothing');

  find(panel, 'Finish picking').handlers.click();
  await tick();
  writes[5].resolve({ok: true, confirm: ASK, order: ORDER, tote: null});
  await tick();
  find(panel, 'Finish anyway').handlers.click();
  await tick();
  assert.deepEqual(writes[6].body, {pick_code: 'TST27-ALPHA-SUP-1', confirm_empty: true});
  const short = [];
  for (let i = 1; i <= 12; i += 1) { short.push({words: 'Item ' + i, short: i}); }
  writes[6].resolve({ok: true, message: '12 lines short.', state: 'PARTIAL', warn: true,
    short: short, order: ORDER, tote: null});
  await tick();
  assert.equal(lastTone, 'warn', 'a Finish that needs a person shows in amber, not green');
  const done = texts(panel);
  assert.ok(done.includes('Scan the next order label or a tote.'));
  assert.ok(done.indexOf('Short:') > done.indexOf('Scan the next order label or a tote.'));
  assert.ok(done.includes('Item 1: 1 short') && done.includes('Item 10: 10 short'));
  assert.ok(!done.includes('Item 11: 11 short') && done.includes('and 2 more'));
  p = onScan('C-0051');
  await tick();
  assert.deepEqual(writes[7].body, {code: 'C-0051', pick_code: null, tote_code: null});
  writes[7].resolve({ok: true, message: 'Order open. Destination Loc: C-0051.', order: ORDER,
    tote: 'C-0051'});
  await p;
  find(panel, 'Finish picking').handlers.click();
  await tick();
  writes[8].resolve({ok: true, message: 'Complete. 1 tote label printing.', state: 'COMPLETE',
    warn: false, short: [], order: ORDER, tote: null});
  await tick();
  assert.equal(lastTone, 'ok', 'a clean Finish stays green');

  assert.equal(held, false, 'nothing on the page is unsaved');
  const source = fs.readFileSync(process.env.PICK_JS, 'utf8');
  assert.ok(!/localStorage|sessionStorage|indexedDB/.test(source));
  console.log('pick ok');
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_station_script_keeps_only_codes_between_scans(tmp_path):
    """Drives the page script on a stub DOM under node; no browser is involved."""
    path = tmp_path / "pick_flow.js"
    path.write_text(FLOW)
    result = subprocess.run(["node", str(path)], capture_output=True, text=True,
                            env={**os.environ, "PICK_JS": SCRIPT})
    assert result.returncode == 0, result.stderr
    assert "pick ok" in result.stdout


RESUME_TAIL = r"""
const ORDER = {public_id: 'TST27-ALPHA-SUP-1', department: 'Alpha Team', pickup: null,
  state: 'IN_PROGRESS', lines: [{words: 'Blue Pen', needed: 40, picked: 15, kind: 'COUNTED',
  take: [], category: 'Paper'}]};
(async () => {
  await tick();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].path, '/resume');
  writes[0].resolve({ok: true, order: ORDER, tote: 'C-0050',
    message: 'Back on TST27-ALPHA-SUP-1. Destination Loc: C-0050.'});
  await tick();
  assert.ok(texts(panel).includes('Destination Loc: C-0050') && texts(panel).includes('Blue Pen'));
  assert.equal(lastMsg, 'Back on TST27-ALPHA-SUP-1. Destination Loc: C-0050.');
  const p = onScan('PEN-123');
  await tick();
  assert.deepEqual(writes[1].body,
    {code: 'PEN-123', pick_code: 'TST27-ALPHA-SUP-1', tote_code: 'C-0050'});
  console.log('resume ok');
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_start_up_draws_the_resumed_order(tmp_path):
    """Runs the page script's start-up against a stub that answers resume with an order."""
    path = tmp_path / "pick_resume.js"
    path.write_text(FLOW.split("const ORDER")[0] + RESUME_TAIL)
    result = subprocess.run(["node", str(path)], capture_output=True, text=True,
                            env={**os.environ, "PICK_JS": SCRIPT})
    assert result.returncode == 0, result.stderr
    assert "resume ok" in result.stdout


PURE = r"""
const assert = require('assert');
const pick = require(process.env.PICK_JS);
assert.equal(pick.lineCount({kind: 'PLACEHOLDER', picked: 0, needed: 2}), 'nothing to pick');
assert.equal(pick.lineCount({kind: 'AT_PICKUP', picked: 0, needed: 2}), 'at pickup');
assert.equal(pick.lineCount({kind: 'COUNTED', picked: 3, needed: 5}), '3 / 5');
assert.equal(pick.takeText({take: ['U-00412'], untagged: 0}), 'take U-00412');
assert.equal(pick.takeText({take: [], untagged: 1}), '1 untagged asset: tag it first');
assert.equal(pick.takeText({take: ['U-1'], untagged: 2}),
  'take U-1 \u00b7 2 untagged assets: tag them first');
assert.equal(pick.takeText({take: [], untagged: 0}), '');
assert.deepEqual(pick.padLines({item: 'Gloves', needed: 246, picked: 150, remaining: 96}, 'C-0050'),
  ['Gloves', 'Still needed: 96', 'Destination Loc: C-0050']);
assert.equal(pick.overText(36), 'Only 36 more needed. Take the extras out.');
console.log('pure ok');
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_station_helpers(tmp_path):
    """Runs the station's pure helpers under node, with no DOM."""
    path = tmp_path / "pick_pure.js"
    path.write_text(PURE)
    result = subprocess.run(["node", str(path)], capture_output=True, text=True,
                            env={**os.environ, "PICK_JS": SCRIPT})
    assert result.returncode == 0, result.stderr
    assert "pure ok" in result.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_resume_keeps_the_sign_in_notice(tmp_path):
    """A flag notice shown at start-up stays when the resumed order's message arrives."""
    path = tmp_path / "pick_resume_notice.js"
    tail = RESUME_TAIL.replace(
        "assert.equal(lastMsg, 'Back on TST27-ALPHA-SUP-1. Destination Loc: C-0050.');",
        "assert.equal(lastMsg, 'Your flag from before sign-in was sent. "
        "Back on TST27-ALPHA-SUP-1. Destination Loc: C-0050.');")
    assert tail != RESUME_TAIL
    path.write_text("globalThis.NOTICE = 'Your flag from before sign-in was sent.';\n"
                    + FLOW.split("const ORDER")[0] + tail)
    result = subprocess.run(["node", str(path)], capture_output=True, text=True,
                            env={**os.environ, "PICK_JS": SCRIPT})
    assert result.returncode == 0, result.stderr
    assert "resume ok" in result.stdout
