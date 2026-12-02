(function () {
  "use strict";

  function pad(value) {
    return String(value).padStart(2, "0");
  }

  function addThirtyMinutes(localIso) {
    if (typeof localIso !== "string" || localIso.length !== 16 ||
        !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(localIso)) {
      return null;
    }
    var parts = localIso.split("T");
    var d = parts[0].split("-").map(Number);
    var t = parts[1].split(":").map(Number);
    // Date.UTC treats years 0–99 as 1900–1999. Use an equivalent Gregorian
    // year for validation, then restore the original year before adding time.
    var calendarYear = d[0] < 100 ? d[0] + 400 : d[0];
    var dt = new Date(Date.UTC(calendarYear, d[1] - 1, d[2], t[0], t[1]));
    if (d[0] === 0 || dt.getUTCFullYear() !== calendarYear ||
        dt.getUTCMonth() + 1 !== d[1] || dt.getUTCDate() !== d[2] ||
        dt.getUTCHours() !== t[0] || dt.getUTCMinutes() !== t[1]) {
      return null;
    }
    dt.setUTCFullYear(d[0]);
    // Use UTC as a calendar for the Shanghai wall time, independent of browser DST.
    dt = new Date(dt.getTime() + 30 * 60 * 1000);
    if (dt.getUTCFullYear() > 9999) {
      return "";
    }
    return (
      String(dt.getUTCFullYear()).padStart(4, "0") +
      "-" +
      pad(dt.getUTCMonth() + 1) +
      "-" +
      pad(dt.getUTCDate()) +
      "T" +
      pad(dt.getUTCHours()) +
      ":" +
      pad(dt.getUTCMinutes())
    );
  }

  function expireSlots() {
    var slots = Array.from(document.querySelectorAll("form[data-slot-start], tr[data-slot-start]"), function (slot) {
      return {
        startMs: Date.parse(slot.dataset.slotStart),
        status: slot.querySelector("[data-slot-status]"),
        button: slot.querySelector("[data-slot-book]")
      };
    });
    if (!slots.length) {
      return;
    }
    var timer;

    function update() {
      clearTimeout(timer);
      var now = Date.now();
      var next = Infinity;
      slots = slots.filter(function (slot) {
        if (now >= slot.startMs) {
          slot.status.textContent = "Expired";
          slot.status.classList.remove("status-accepted");
          if (slot.button) {
            slot.button.disabled = true;
          }
          return false;
        }
        if (Number.isFinite(slot.startMs)) {
          next = Math.min(next, slot.startMs - now);
        }
        return true;
      });
      if (Number.isFinite(next)) {
        timer = setTimeout(update, Math.min(next, 2147483647));
      }
    }

    document.addEventListener("visibilitychange", update);
    window.addEventListener("pageshow", update);
    update();
  }

  document.addEventListener("DOMContentLoaded", function () {
    expireSlots();
    var startInput = document.querySelector('input[data-slot-start="true"]');
    var endInput = document.querySelector('input[data-slot-end="true"]');
    if (!startInput || !endInput) {
      return;
    }
    startInput.addEventListener("change", function () {
      var computed = addThirtyMinutes(startInput.value);
      if (computed !== null) {
        endInput.value = computed;
      }
    });
  });
})();
