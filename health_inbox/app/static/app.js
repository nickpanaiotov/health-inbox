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

  // The pairing code must carry the address this browser uses to reach Home
  // Assistant. The server sees it only through headers, which a proxy can
  // hide, so report it once from the window if the two differ.
  var pairing = document.querySelector(".pairing[data-seen-host]");
  if (pairing && pairing.dataset.settled !== "yes") {
    var here = window.location.hostname;
    if (here && here !== pairing.dataset.seenHost) {
      var url = new URL(window.location.href);
      url.searchParams.set("browser", here);
      window.location.replace(url.toString());
    }
  }

  var all = document.getElementById("select-all");
  if (all) {
    var boxes = document.querySelectorAll('input[name="ids"][form="bulk"]');
    all.hidden = false;
    all.addEventListener("change", function () {
      boxes.forEach(function (box) { box.checked = all.checked; });
    });
  }
})();
