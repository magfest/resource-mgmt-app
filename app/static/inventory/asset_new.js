/* Add an asset: picking an item shows its boxes, and a scan moves to the next box. */
(function () {
  'use strict';
  var form = document.getElementById('asset-new');
  var choose = form.elements.choose_item;

  // While it is a submit button, Enter in any box would press it, since it comes first.
  choose.type = 'button';
  choose.hidden = true;
  form.elements.item_id.addEventListener('change', function () {
    choose.type = 'submit';
    choose.click();
    choose.type = 'button';
  });

  // A USB scanner types the number, then Enter, which would save a half-filled form.
  form.addEventListener('keydown', function (event) {
    if (event.key !== 'Enter' || event.target.dataset.scan === undefined) return;
    event.preventDefault();
    var boxes = Array.from(form.elements).filter(function (el) {
      return el.type !== 'hidden' && el.type !== 'fieldset' && !el.hidden;
    });
    boxes[boxes.indexOf(event.target) + 1].focus();
  });
})();
