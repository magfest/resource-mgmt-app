// Fetches the list in #live-rows again every 10 seconds while the tab is showing. Ticked rows
// stay ticked and opened sections stay open. Keep typed fields outside the list, which is redrawn.
(function () {
  'use strict';

  var EVERY_MS = 10000;
  // Every fetch renews the sign-in, so an unattended page must stop asking.
  var PAUSE_MS = 30 * 60 * 1000;
  var PAUSED = 'Paused. Tap the page to keep updating.';
  var NOT_UPDATING = 'Not updating. Reload the page.';
  var rows = document.getElementById('live-rows');
  var status = document.getElementById('live-status');
  var shown = null;     // the last list fetched; an unchanged one is not drawn again
  var fetching = false;
  var lastInput = Date.now();

  function ticks() { return Array.prototype.slice.call(rows.querySelectorAll('input[name="unit_id"]')); }

  function sections() { return Array.prototype.slice.call(rows.querySelectorAll('details[id]')); }

  function draw(html) {
    var ticked = ticks().filter(function (box) { return box.checked; })
      .map(function (box) { return box.value; });
    var open = sections().filter(function (section) { return section.open; })
      .map(function (section) { return section.id; });
    var active = document.activeElement;
    var focused = active && rows.contains(active) ? active.value : null;
    rows.innerHTML = html;
    sections().forEach(function (section) { section.open = open.indexOf(section.id) !== -1; });
    ticks().forEach(function (box) {
      box.checked = ticked.indexOf(box.value) !== -1;
      if (focused && box.value === focused) { box.focus({preventScroll: true}); }
    });
  }

  function refresh() {
    if (document.hidden || fetching) { return; }
    if (Date.now() - lastInput > PAUSE_MS) {
      status.textContent = PAUSED;
      return;
    }
    fetching = true;
    // A redirect means the sign-in ended. It must not be followed and drawn as the list.
    fetch(rows.dataset.url, {redirect: 'manual', cache: 'no-store'}).then(function (response) {
      if (!response.ok) { throw new Error('refused'); }
      return response.text();
    }).then(function (html) {
      if (html !== shown) { draw(html); }
      shown = html;
      status.textContent = '';
    }).catch(function () {
      status.textContent = NOT_UPDATING;
    }).then(function () { fetching = false; });
  }

  function active() {
    var wasPaused = Date.now() - lastInput > PAUSE_MS;
    lastInput = Date.now();
    if (wasPaused) { refresh(); }
  }

  ['pointerdown', 'keydown', 'wheel', 'touchmove'].forEach(function (type) {
    document.addEventListener(type, active, {passive: true});
  });
  setInterval(refresh, EVERY_MS);
  document.addEventListener('visibilitychange', refresh);
})();
