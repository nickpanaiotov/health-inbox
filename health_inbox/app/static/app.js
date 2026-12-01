// Progressive enhancement only: every action also works without this file.
(function () {
  "use strict";

  // Row selects assign on change, so their "Set" buttons are not needed.
  document.querySelectorAll("form.row-assign").forEach(function (form) {
    var select = form.querySelector("select");
    var button = form.querySelector("button");
    if (!select || !button) return;
    button.hidden = true;
    select.addEventListener("change", function () { form.submit(); });
  });

  var all = document.getElementById("select-all");
  if (all) {
    var boxes = document.querySelectorAll('input[name="ids"][form="bulk"]');
    all.hidden = false;
    all.addEventListener("change", function () {
      boxes.forEach(function (box) { box.checked = all.checked; });
    });
  }
})();
