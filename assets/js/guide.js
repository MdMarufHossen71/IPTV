/* TV Guide (EPG) — lazy-loaded compact programme data.
 *
 * Upstream XMLTV is filtered by the build pipeline to catalog channels and
 * published as data/epg.json plus epg.xml. This module fetches that JSON
 * only when the guide is opened, and renders one day at a time using the
 * Asia/Dhaka timezone. Channels without programme data are reported
 * honestly instead of showing an invented schedule.
 */
(function (global) {
  "use strict";

  var DHAKA_OFFSET_MS = 6 * 60 * 60 * 1000; // Bangladesh does not observe DST.

  function dhakaTodayKey(now) {
    var shifted = new Date(now.getTime() + DHAKA_OFFSET_MS);
    return shifted.toISOString().slice(0, 10);
  }

  function dayWindowUtc(dayKey) {
    var parts = dayKey.split("-").map(Number);
    var startUtc = Date.UTC(parts[0], parts[1] - 1, parts[2]) - DHAKA_OFFSET_MS;
    return { start: startUtc, end: startUtc + 24 * 60 * 60 * 1000 };
  }

  function shiftDay(dayKey, days) {
    var window = dayWindowUtc(dayKey);
    return new Date(window.start + days * 24 * 60 * 60 * 1000 + DHAKA_OFFSET_MS).toISOString().slice(0, 10);
  }

  var timeFormatter = null;
  function formatTime(isoString) {
    if (!timeFormatter) {
      timeFormatter = new Intl.DateTimeFormat("en-GB", {
        timeZone: "Asia/Dhaka",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      });
    }
    var date = new Date(isoString);
    return isNaN(date.getTime()) ? "" : timeFormatter.format(date);
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  var state = {
    root: null,
    data: null,
    catalog: [],
    day: dhakaTodayKey(new Date()),
    query: "",
    loaded: false,
    loading: false,
  };

  function programmesForDay(channelEpg, dayKey) {
    var window = dayWindowUtc(dayKey);
    var now = Date.now();
    return (channelEpg.programmes || []).filter(function (programme) {
      var start = new Date(programme.start).getTime();
      var end = new Date(programme.end).getTime();
      if (isNaN(start) || isNaN(end)) return false;
      return start < window.end && end > window.start;
    }).map(function (programme) {
      var start = new Date(programme.start).getTime();
      var end = new Date(programme.end).getTime();
      return {
        programme: programme,
        isNow: now >= start && now < end,
      };
    });
  }

  function render() {
    var root = state.root;
    if (!root) return;
    root.textContent = "";
    if (!state.data) {
      var note = el("p", "empty-msg", "No programme data could be loaded. The guide is rebuilt automatically every six hours; please try again later.");
      root.appendChild(note);
      return;
    }
    var data = state.data;
    var query = state.query.trim().toLowerCase();
    var rows = [];
    Object.keys(data.channels || {}).forEach(function (tvgId) {
      var channelEpg = data.channels[tvgId];
      var dayProgrammes = programmesForDay(channelEpg, state.day);
      if (!dayProgrammes.length) return;
      var haystack = (channelEpg.name + " " + tvgId).toLowerCase();
      if (query && haystack.indexOf(query) === -1) return;
      rows.push({ tvgId: tvgId, channelEpg: channelEpg, programmes: dayProgrammes });
    });
    rows.sort(function (a, b) {
      return a.channelEpg.name.localeCompare(b.channelEpg.name);
    });

    var matchedInCatalog = rows.length;
    var totalWithEpg = Object.keys(data.channels || {}).length;
    var summary = el(
      "p",
      "muted-text guide-summary",
      matchedInCatalog + " channel(s) with programmes on " + state.day + " (Asia/Dhaka) · " + totalWithEpg + " channels have guide data in total"
    );
    root.appendChild(summary);

    if (!rows.length) {
      root.appendChild(el("p", "empty-msg", "No programmes found for this day. Try another date."));
      return;
    }

    var list = el("div", "guide-list");
    rows.forEach(function (row) {
      var card = el("article", "guide-card");
      var head = el("div", "guide-card-head");
      if (row.channelEpg.logo && global.IptvData.isSafeHttpUrl(row.channelEpg.logo)) {
        var logo = el("img", "guide-logo");
        logo.src = row.channelEpg.logo;
        logo.alt = "";
        logo.loading = "lazy";
        logo.addEventListener("error", function () { logo.style.display = "none"; });
        head.appendChild(logo);
      }
      head.appendChild(el("h3", "guide-channel-name", row.channelEpg.name));
      card.appendChild(head);

      var nowProgramme = row.programmes.filter(function (p) { return p.isNow; })[0];
      var items = row.programmes.slice(0, 30);
      var ul = el("ul", "guide-programmes");
      items.forEach(function (entry) {
        var programme = entry.programme;
        var li = el("li", entry.isNow ? "guide-programme is-now" : "guide-programme");
        var time = el("span", "guide-time", formatTime(programme.start) + "–" + formatTime(programme.end));
        var title = el("span", "guide-title", programme.title || "Programme");
        li.appendChild(time);
        li.appendChild(title);
        if (entry.isNow) li.appendChild(el("span", "now-badge", "NOW"));
        if (programme.desc) {
          li.appendChild(el("span", "guide-desc", programme.desc));
        }
        ul.appendChild(li);
      });
      if (nowProgramme) {
        var nowLine = el("p", "guide-now-line", "Now: " + (nowProgramme.programme.title || "Programme"));
        card.appendChild(nowLine);
      }
      card.appendChild(ul);
      list.appendChild(card);
    });
    root.appendChild(list);
  }

  function buildControls() {
    var root = state.root;
    root.textContent = "";
    var controls = el("div", "guide-controls");
    var prevBtn = el("button", "btn btn-inline-ghost", "← Prev day");
    var todayBtn = el("button", "btn btn-inline-ghost", "Today");
    var nextBtn = el("button", "btn btn-inline-ghost", "Next day →");
    var dateInput = document.createElement("input");
    dateInput.type = "date";
    dateInput.value = state.day;
    dateInput.setAttribute("aria-label", "Guide date");
    var searchInput = document.createElement("input");
    searchInput.type = "search";
    searchInput.placeholder = "Search guide channels…";
    searchInput.setAttribute("aria-label", "Search guide channels");
    searchInput.value = state.query;

    prevBtn.addEventListener("click", function () {
      state.day = shiftDay(state.day, -1);
      dateInput.value = state.day;
      renderBody();
    });
    nextBtn.addEventListener("click", function () {
      state.day = shiftDay(state.day, 1);
      dateInput.value = state.day;
      renderBody();
    });
    todayBtn.addEventListener("click", function () {
      state.day = dhakaTodayKey(new Date());
      dateInput.value = state.day;
      renderBody();
    });
    dateInput.addEventListener("change", function () {
      if (/^\d{4}-\d{2}-\d{2}$/.test(dateInput.value)) {
        state.day = dateInput.value;
        renderBody();
      }
    });
    var debounceTimer = null;
    searchInput.addEventListener("input", function () {
      clearTimeout(debounceTimer);
      debounceTimer = setTimeout(function () {
        state.query = searchInput.value;
        renderBody();
      }, 200);
    });

    controls.appendChild(prevBtn);
    controls.appendChild(todayBtn);
    controls.appendChild(nextBtn);
    controls.appendChild(dateInput);
    controls.appendChild(searchInput);
    root.appendChild(controls);
    var body = el("div", "guide-body");
    root.appendChild(body);
    state.body = body;
  }

  function renderBody() {
    if (!state.body) return;
    var previousRoot = state.root;
    state.root = state.body;
    render();
    state.root = previousRoot;
  }

  function load() {
    if (state.loaded || state.loading) return Promise.resolve(state.data);
    state.loading = true;
    if (state.body) state.body.textContent = "Loading programme data…";
    return global.IptvData.fetchJson("data/epg.json").then(function (data) {
      state.data = data;
      state.loaded = true;
      state.loading = false;
      renderBody();
      return data;
    }).catch(function () {
      state.data = null;
      state.loaded = true;
      state.loading = false;
      renderBody();
      return null;
    });
  }

  function init(root, catalog, options) {
    if (!root || state.root) return;
    state.root = root;
    state.catalog = catalog || [];
    buildControls();
    var lazy = !options || options.lazy !== false;
    if (!lazy) {
      load();
      return;
    }
    // Lazy: fetch the (relatively large) EPG JSON only when the guide
    // section approaches the viewport or the user asks for it.
    if ("IntersectionObserver" in global) {
      var observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            observer.disconnect();
            load();
          }
        });
      }, { rootMargin: "400px" });
      observer.observe(root);
    }
  }

  global.IptvGuide = {
    init: init,
    load: load,
    dhakaTodayKey: dhakaTodayKey,
    dayWindowUtc: dayWindowUtc,
  };
})(window);
