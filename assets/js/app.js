/* Home / directory: filters, cards, countries, categories, recent,
 * favorites and the maintenance dashboard. All catalog data is rendered
 * with DOM APIs and textContent (never innerHTML with external data).
 */
(function () {
  "use strict";

  var RECENT_KEY = "iptv_recent";
  var FAVORITES_KEY = "iptv_favorites";
  var CATEGORY_KEY = "iptv_category";
  var MAX_RECENT = 12;

  var state = {
    channels: [],
    filtered: [],
    search: "",
    category: "all",
    country: "all",
    language: "all",
    quality: "all",
    sort: "priority",
    radioOnly: false,
    favorites: new Set(),
  };

  function loadFavorites() {
    var raw = window.IptvData.storageGet(FAVORITES_KEY, []);
    state.favorites = new Set(Array.isArray(raw) ? raw.filter(function (v) { return typeof v === "string"; }) : []);
  }

  function saveFavorites() {
    window.IptvData.storageSet(FAVORITES_KEY, Array.from(state.favorites));
  }

  function loadRecent() {
    var raw = window.IptvData.storageGet(RECENT_KEY, []);
    return Array.isArray(raw) ? raw.filter(function (e) { return e && typeof e.id === "string"; }) : [];
  }

  function pushRecent(channel) {
    var recent = loadRecent().filter(function (entry) { return entry.id !== channel.id; });
    recent.unshift({ id: channel.id, name: channel.name, watchedAt: new Date().toISOString() });
    window.IptvData.storageSet(RECENT_KEY, recent.slice(0, MAX_RECENT));
  }

  function debounce(fn, ms) {
    var timer = null;
    return function () {
      var args = arguments;
      var self = this;
      clearTimeout(timer);
      timer = setTimeout(function () { fn.apply(self, args); }, ms || 250);
    };
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  var grid;
  var resultCountEl;
  var searchInput;
  var countryFilter;
  var languageFilter;
  var qualityFilter;
  var sortSelect;
  var radioOnlyInput;
  var tabsScroll;
  var template;

  function channelHaystack(channel) {
    var parts = [channel.name, channel.id, channel.tvg_id || "", channel.category, channel.country_name, channel.country];
    (channel.alt_names || []).forEach(function (a) { parts.push(a); });
    (channel.alternate_names || []).forEach(function (a) { parts.push(a); });
    (channel.languages || []).forEach(function (l) { parts.push(l); });
    (channel.categories || []).forEach(function (c) { parts.push(c); });
    return parts.join(" ").toLowerCase();
  }

  function bestQualityValue(channel) {
    var rank = { "4K": 50, "1080p": 40, "720p": 30, "576p": 20, "480p": 10, "SD": 5 };
    var best = "";
    var bestRank = -1;
    (channel.streams || []).forEach(function (stream) {
      var value = rank[stream.quality] || 0;
      if (value > bestRank) {
        bestRank = value;
        best = stream.quality || "";
      }
    });
    return best || channel.quality || "";
  }

  function collectQualities(channel) {
    var values = new Set();
    (channel.streams || []).forEach(function (stream) {
      if (stream.quality) values.add(stream.quality);
    });
    if (channel.quality) values.add(channel.quality);
    return values;
  }

  function applyFilters() {
    var query = state.search.trim().toLowerCase();
    state.filtered = state.channels.filter(function (channel) {
      if (state.category === "favorites") {
        if (!state.favorites.has(channel.id)) return false;
      } else if (state.category !== "all") {
        var wanted = state.category.toLowerCase();
        var cats = (channel.categories || [channel.category]).map(function (c) { return String(c).toLowerCase(); });
        if (wanted === "bangladeshi") {
          if (channel.country !== "BD") return false;
        } else if (cats.indexOf(wanted) === -1 && String(channel.category).toLowerCase() !== wanted) {
          return false;
        }
      }
      if (state.country !== "all" && channel.country !== state.country) return false;
      if (state.language !== "all" && (channel.languages || []).indexOf(state.language) === -1) return false;
      if (state.quality !== "all" && !collectQualities(channel).has(state.quality)) return false;
      if (state.radioOnly && !channel.is_radio) return false;
      if (query && channelHaystack(channel).indexOf(query) === -1) return false;
      return true;
    });

    if (state.sort === "name") {
      state.filtered.sort(function (a, b) { return a.name.localeCompare(b.name); });
    } else if (state.sort === "quality") {
      var rank = { "4K": 50, "1080p": 40, "720p": 30, "576p": 20, "480p": 10, SD: 5 };
      state.filtered.sort(function (a, b) {
        return (rank[bestQualityValue(b)] || 0) - (rank[bestQualityValue(a)] || 0) || a.name.localeCompare(b.name);
      });
    } else if (state.sort === "streams") {
      state.filtered.sort(function (a, b) {
        return b.stream_count - a.stream_count || a.name.localeCompare(b.name);
      });
    } else {
      state.filtered.sort(function (a, b) {
        return (b.priority || 0) - (a.priority || 0) || a.name.localeCompare(b.name);
      });
    }
  }

  function showSkeletons(count) {
    grid.textContent = "";
    for (var i = 0; i < (count || 12); i++) {
      var skeleton = el("div", "skeleton");
      skeleton.setAttribute("aria-hidden", "true");
      grid.appendChild(skeleton);
    }
  }

  function buildCard(channel) {
    var node = template.content.firstElementChild.cloneNode(true);
    node.setAttribute("data-channel-id", channel.id);
    node.dataset.id = channel.id;

    var logo = node.querySelector(".channel-logo");
    var fallback = node.querySelector(".logo-fallback-text");
    var liveBadge = node.querySelector(".live-badge");
    var dot = node.querySelector(".status-dot");
    var streamsBadge = node.querySelector(".streams-badge");
    var qualityBadge = node.querySelector(".quality-badge");
    var name = node.querySelector(".channel-name");
    var catBadge = node.querySelector(".cat-badge");
    var countryBadge = node.querySelector(".country-badge");
    var langBadge = node.querySelector(".lang-badge");
    var watchBtn = node.querySelector(".btn-watch");
    var favBtn = node.querySelector(".btn-fav");
    var shareBtn = node.querySelector(".btn-share");

    name.textContent = channel.name;
    catBadge.textContent = channel.category;
    countryBadge.textContent = channel.country_name || channel.country || "";
    if (langBadge) langBadge.textContent = channel.language || "";
    dot.dataset.id = channel.id;
    var availability = channel.channel_availability && channel.channel_availability.status;
    dot.className = "status-dot " + (window.IptvVerify ? dotClass(availability) : "");
    dot.title = availabilityLabel(availability) + " · " + channel.stream_count + " stream(s)";

    var isLiveFormat = (channel.streams || []).some(function (s) { return s.protocol === "hls"; });
    liveBadge.style.display = isLiveFormat ? "inline-flex" : "none";
    if (streamsBadge) {
      streamsBadge.textContent = channel.stream_count + (channel.stream_count === 1 ? " stream" : " streams");
      streamsBadge.style.display = channel.stream_count > 1 ? "inline-flex" : "none";
    }
    var quality = bestQualityValue(channel);
    if (qualityBadge) {
      qualityBadge.textContent = quality;
      qualityBadge.style.display = quality ? "inline-flex" : "none";
    }

    if (channel.logo && window.IptvData.isSafeHttpUrl(channel.logo)) {
      logo.src = channel.logo;
      logo.alt = channel.name;
      logo.addEventListener("error", function () {
        logo.style.display = "none";
        fallback.style.display = "block";
        fallback.textContent = channel.name;
      }, { once: true });
    } else {
      logo.style.display = "none";
      fallback.style.display = "block";
      fallback.textContent = channel.name;
    }

    if (availability === "offline") {
      node.classList.add("offline");
    }

    function refreshFav() {
      var active = state.favorites.has(channel.id);
      favBtn.textContent = active ? "★" : "☆";
      favBtn.classList.toggle("active", active);
      favBtn.setAttribute("aria-pressed", active ? "true" : "false");
    }
    refreshFav();

    function openPlayer() {
      pushRecent(channel);
      window.location.href = "player.html?id=" + encodeURIComponent(channel.id);
    }

    watchBtn.addEventListener("click", function (event) {
      event.stopPropagation();
      openPlayer();
    });

    node.addEventListener("keydown", function (event) {
      if (event.key === "Enter" && event.target === node) openPlayer();
    });

    favBtn.addEventListener("click", function (event) {
      event.stopPropagation();
      if (state.favorites.has(channel.id)) state.favorites.delete(channel.id);
      else state.favorites.add(channel.id);
      saveFavorites();
      refreshFav();
      if (state.category === "favorites") {
        applyFilters();
        renderChannels();
      }
      renderRecent();
    });

    shareBtn.addEventListener("click", function (event) {
      event.stopPropagation();
      var url = window.location.origin + window.location.pathname.replace(/index\.html$/, "") + "player.html?id=" + encodeURIComponent(channel.id);
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(url).then(function () {
          shareBtn.textContent = "✓";
          setTimeout(function () { shareBtn.textContent = "🔗"; }, 1500);
        }).catch(function () {
          shareBtn.textContent = "🔗";
          window.prompt("Copy this link:", url);
        });
      } else {
        window.prompt("Copy this link:", url);
      }
    });

    node.addEventListener("click", function (event) {
      if (event.target === node) openPlayer();
    });

    return node;
  }

  function dotClass(availability) {
    if (availability === "available") return "live";
    if (availability === "offline") return "dead";
    if (availability === "degraded") return "degraded";
    return "";
  }

  function availabilityLabel(status) {
    if (window.IptvVerify) return window.IptvVerify.availabilityLabel(status);
    return status || "Unverified";
  }

  function renderChannels() {
    grid.textContent = "";
    if (!state.filtered.length) {
      grid.appendChild(el("p", "empty-msg", "No channels matched your filters. Try clearing the search or choosing another category/country."));
      resultCountEl.textContent = "0 channels";
      return;
    }
    var fragment = document.createDocumentFragment();
    state.filtered.forEach(function (channel) {
      fragment.appendChild(buildCard(channel));
    });
    grid.appendChild(fragment);
    resultCountEl.textContent = state.filtered.length + (state.filtered.length === 1 ? " channel" : " channels");
    if (window.IptvVerify) {
      window.IptvVerify.annotateCards(state.filtered).catch(function () {});
    }
  }

  function populateSelect(select, values, allLabel) {
    select.textContent = "";
    var all = document.createElement("option");
    all.value = "all";
    all.textContent = allLabel;
    select.appendChild(all);
    values.forEach(function (value) {
      var option = document.createElement("option");
      option.value = value.value;
      option.textContent = value.label;
      select.appendChild(option);
    });
  }

  function populateFilters() {
    var countries = new Map();
    var languages = new Set();
    state.channels.forEach(function (channel) {
      if (channel.country) {
        countries.set(channel.country, channel.country_name || channel.country);
      }
      (channel.languages || []).forEach(function (lang) { languages.add(lang); });
    });
    var countryValues = Array.from(countries.entries())
      .sort(function (a, b) { return a[1].localeCompare(b[1]); })
      .map(function (entry) { return { value: entry[0], label: entry[1] + " (" + entry[0] + ")" }; });
    // Bangladesh first for quick access.
    countryValues.sort(function (a, b) {
      if (a.value === "BD") return -1;
      if (b.value === "BD") return 1;
      return a.label.localeCompare(b.label);
    });
    populateSelect(countryFilter, countryValues, "All Countries");
    var languageValues = Array.from(languages).sort().map(function (lang) {
      return { value: lang, label: lang };
    });
    populateSelect(languageFilter, languageValues, "All Languages");
  }

  function populateTabs() {
    tabsScroll.textContent = "";
    var counts = new Map();
    state.channels.forEach(function (channel) {
      var cats = new Set(channel.categories && channel.categories.length ? channel.categories : [channel.category]);
      cats.forEach(function (cat) {
        counts.set(cat, (counts.get(cat) || 0) + 1);
      });
    });
    var bdCount = state.channels.filter(function (c) { return c.country === "BD"; }).length;
    var tabs = [{ value: "all", label: "All" }];
    if (bdCount) tabs.push({ value: "Bangladeshi", label: "🇧🇩 BD (" + bdCount + ")" });
    var preferredOrder = ["News", "Sports", "Entertainment", "Movies", "Music", "Kids", "Documentary", "Lifestyle", "Comedy", "Religious", "Business", "Weather", "Animation", "Family", "General", "Travel", "Series"];
    preferredOrder.forEach(function (cat) {
      if (counts.has(cat)) tabs.push({ value: cat, label: cat + " (" + counts.get(cat) + ")" });
    });
    Array.from(counts.keys()).sort().forEach(function (cat) {
      if (!tabs.some(function (t) { return t.value === cat; })) {
        tabs.push({ value: cat, label: cat + " (" + counts.get(cat) + ")" });
      }
    });
    tabs.push({ value: "favorites", label: "⭐ Favorites (" + state.favorites.size + ")" });

    tabs.forEach(function (tab) {
      var button = el("button", "tab" + (state.category === tab.value ? " active" : ""), tab.label);
      button.type = "button";
      button.dataset.category = tab.value;
      button.addEventListener("click", function () {
        setCategory(tab.value);
      });
      tabsScroll.appendChild(button);
    });
  }

  function syncTabs() {
    tabsScroll.querySelectorAll(".tab").forEach(function (tabEl) {
      tabEl.classList.toggle("active", tabEl.dataset.category === state.category);
    });
  }

  function setCategory(value) {
    state.category = value;
    window.IptvData.storageSet(CATEGORY_KEY, value);
    syncTabs();
    applyFilters();
    renderChannels();
  }

  function renderHero(catalogMeta) {
    var hero = document.getElementById("heroStats");
    if (!hero) return;
    hero.textContent = "";
    var totalStreams = state.channels.reduce(function (sum, c) { return sum + c.stream_count; }, 0);
    var bdCount = state.channels.filter(function (c) { return c.country === "BD"; }).length;
    var countries = new Set(state.channels.map(function (c) { return c.country; }).filter(Boolean)).size;
    var chips = [
      state.channels.length + " channels",
      bdCount + " Bangladeshi",
      countries + " countries",
      totalStreams + " stream links",
    ];
    if (catalogMeta && catalogMeta.generated_at) {
      chips.push("Updated " + catalogMeta.generated_at.slice(0, 10));
    }
    chips.forEach(function (text) {
      hero.appendChild(el("span", "stat-chip", text));
    });
  }

  function renderCountries() {
    var root = document.getElementById("countryGrid");
    var summary = document.getElementById("countrySummary");
    if (!root) return;
    root.textContent = "";
    var counts = new Map();
    state.channels.forEach(function (channel) {
      var code = channel.country || "—";
      var label = channel.country_name || code;
      if (!counts.has(code)) counts.set(code, { code: code, label: label, count: 0 });
      counts.get(code).count += 1;
    });
    var entries = Array.from(counts.values()).sort(function (a, b) {
      if (a.code === "BD") return -1;
      if (b.code === "BD") return 1;
      return b.count - a.count || a.label.localeCompare(b.label);
    });
    if (summary) summary.textContent = entries.length + " countries represented";
    entries.forEach(function (entry) {
      var card = el("button", "directory-card", "");
      card.type = "button";
      card.appendChild(el("span", "directory-card-title", entry.label));
      card.appendChild(el("span", "directory-card-meta", entry.count + (entry.count === 1 ? " channel" : " channels") + (entry.code !== "—" ? " · " + entry.code : "")));
      card.addEventListener("click", function () {
        state.country = entry.code === "—" ? "all" : entry.code;
        countryFilter.value = state.country;
        applyFilters();
        renderChannels();
        document.getElementById("live").scrollIntoView({ behavior: "smooth" });
      });
      root.appendChild(card);
    });
  }

  function renderCategories() {
    var root = document.getElementById("categoryGrid");
    var summary = document.getElementById("categorySummary");
    if (!root) return;
    root.textContent = "";
    var counts = new Map();
    state.channels.forEach(function (channel) {
      var cats = new Set(channel.categories && channel.categories.length ? channel.categories : [channel.category]);
      cats.forEach(function (cat) {
        counts.set(cat, (counts.get(cat) || 0) + 1);
      });
    });
    var entries = Array.from(counts.entries()).sort(function (a, b) {
      return b[1] - a[1] || a[0].localeCompare(b[0]);
    });
    if (summary) summary.textContent = entries.length + " categories";
    entries.forEach(function (entry) {
      var card = el("button", "directory-card", "");
      card.type = "button";
      card.appendChild(el("span", "directory-card-title", entry[0]));
      card.appendChild(el("span", "directory-card-meta", entry[1] + (entry[1] === 1 ? " channel" : " channels")));
      card.addEventListener("click", function () {
        setCategory(entry[0]);
        document.getElementById("live").scrollIntoView({ behavior: "smooth" });
      });
      root.appendChild(card);
    });
  }

  function renderRecent() {
    var root = document.getElementById("recentList");
    if (!root) return;
    root.textContent = "";
    var byId = new Map(state.channels.map(function (c) { return [c.id, c]; }));
    var recent = loadRecent().filter(function (entry) { return byId.has(entry.id); }).slice(0, MAX_RECENT);
    if (!recent.length) {
      root.appendChild(el("p", "empty-msg", "Channels you watch will appear here."));
      return;
    }
    recent.forEach(function (entry) {
      var channel = byId.get(entry.id);
      var chip = el("button", "recent-chip", "");
      chip.type = "button";
      chip.appendChild(el("span", "recent-name", channel.name));
      chip.appendChild(el("span", "recent-meta", channel.country_name || channel.country || entry.watchedAt.slice(0, 10)));
      chip.addEventListener("click", function () {
        pushRecent(channel);
        window.location.href = "player.html?id=" + encodeURIComponent(channel.id);
      });
      root.appendChild(chip);
    });
  }

  function formatWhen(value) {
    if (!value) return "—";
    var date = new Date(value);
    if (isNaN(date.getTime())) return String(value).slice(0, 19).replace("T", " ");
    return new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Dhaka",
      year: "numeric", month: "short", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false,
    }).format(date) + " (Dhaka)";
  }

  function renderDashboard(catalogMeta, statusReport, healthReport, epgReport, deployment) {
    var root = document.getElementById("statusDashboard");
    if (!root) return;
    root.textContent = "";

    var availabilityCounts = { available: 0, offline: 0, degraded: 0, unverified: 0 };
    state.channels.forEach(function (channel) {
      var status = (channel.channel_availability && channel.channel_availability.status) || "unverified";
      if (availabilityCounts.hasOwnProperty(status)) availabilityCounts[status] += 1;
      else availabilityCounts.unverified += 1;
    });
    if (catalogMeta && catalogMeta.health_counts) {
      Object.keys(catalogMeta.health_counts).forEach(function (key) {
        if (availabilityCounts.hasOwnProperty(key)) availabilityCounts[key] = catalogMeta.health_counts[key];
      });
    }

    var totalStreams = state.channels.reduce(function (sum, c) { return sum + c.stream_count; }, 0);
    var rows = [
      ["Last successful synchronization", catalogMeta ? catalogMeta.generated_at || catalogMeta.last_sync_at : null],
      ["Last stream verification", statusReport ? statusReport.generated_at : null],
      ["Last EPG update", epgReport ? epgReport.generated_at : null],
      ["Last deployment (recorded at build)", deployment ? deployment.staged_at : null],
      ["Total channels", String(state.channels.length) + " (" + totalStreams + " stream links)"],
      ["Online / available channels", String(availabilityCounts.available)],
      ["Offline channels", String(availabilityCounts.offline)],
      ["Degraded channels", String(availabilityCounts.degraded)],
      ["Unverified channels", String(availabilityCounts.unverified)],
      ["Streams checked in last run", statusReport ? String(statusReport.streams_checked || "—") : "—"],
      ["Data source errors (last sync)", catalogMeta && catalogMeta.sources ? "See build report in repository (reports/)" : "—"],
    ];

    var gridEl = el("div", "dashboard-grid");
    rows.forEach(function (row) {
      var cell = el("div", "dashboard-cell");
      cell.appendChild(el("span", "dashboard-label", row[0]));
      var valueText = row[1];
      if (row[0].indexOf("Last") === 0) valueText = formatWhen(valueText);
      cell.appendChild(el("span", "dashboard-value", valueText || "—"));
      gridEl.appendChild(cell);
    });
    root.appendChild(gridEl);

    var note = el(
      "p",
      "muted-text dashboard-note",
      "Static-site note: this page shows the last published automated results bundled with the site. It is not a live server monitor. Full run logs and reports are available as GitHub Actions artifacts and in the repository reports/ folder."
    );
    root.appendChild(note);

    var links = el("p", "dashboard-links muted-text");
    var actionsUrl = "https://github.com/MdMarufHossen71/IPTV/actions";
    var anchor = document.createElement("a");
    anchor.href = actionsUrl;
    anchor.target = "_blank";
    anchor.rel = "noopener";
    anchor.textContent = "View workflow runs on GitHub Actions";
    links.appendChild(anchor);
    root.appendChild(links);
    void healthReport;
  }

  function setupInstallButton() {
    var button = document.getElementById("installBtn");
    if (!button) return;
    var deferredPrompt = null;
    window.addEventListener("beforeinstallprompt", function (event) {
      event.preventDefault();
      deferredPrompt = event;
      button.hidden = false;
    });
    button.addEventListener("click", function () {
      if (!deferredPrompt) return;
      deferredPrompt.prompt();
      deferredPrompt.userChoice.catch(function () {}).finally(function () {
        deferredPrompt = null;
        button.hidden = true;
      });
    });
  }

  function bindFilters() {
    searchInput.addEventListener("input", debounce(function (event) {
      state.search = event.target.value;
      applyFilters();
      renderChannels();
    }, 200));
    countryFilter.addEventListener("change", function (event) {
      state.country = event.target.value;
      applyFilters();
      renderChannels();
    });
    languageFilter.addEventListener("change", function (event) {
      state.language = event.target.value;
      applyFilters();
      renderChannels();
    });
    qualityFilter.addEventListener("change", function (event) {
      state.quality = event.target.value;
      applyFilters();
      renderChannels();
    });
    sortSelect.addEventListener("change", function (event) {
      state.sort = event.target.value;
      applyFilters();
      renderChannels();
    });
    radioOnlyInput.addEventListener("change", function (event) {
      state.radioOnly = event.target.checked;
      applyFilters();
      renderChannels();
    });

    document.querySelectorAll("[data-nav-filter]").forEach(function (link) {
      link.addEventListener("click", function () {
        if (link.getAttribute("data-nav-filter") === "favorites") {
          setCategory("favorites");
        }
      });
    });

    var clearRecentBtn = document.getElementById("clearRecentBtn");
    if (clearRecentBtn) {
      clearRecentBtn.addEventListener("click", function () {
        window.IptvData.storageRemove(RECENT_KEY);
        renderRecent();
      });
    }

    var guideLoadBtn = document.getElementById("guideLoadBtn");
    if (guideLoadBtn) {
      guideLoadBtn.addEventListener("click", function () {
        if (window.IptvGuide) {
          window.IptvGuide.init(document.getElementById("guideRoot"), state.channels, { lazy: false });
        }
      });
    }
  }

  function init() {
    grid = document.getElementById("channelGrid");
    resultCountEl = document.getElementById("resultCount");
    searchInput = document.getElementById("searchInput");
    countryFilter = document.getElementById("countryFilter");
    languageFilter = document.getElementById("languageFilter");
    qualityFilter = document.getElementById("qualityFilter");
    sortSelect = document.getElementById("sortSelect");
    radioOnlyInput = document.getElementById("radioOnly");
    tabsScroll = document.getElementById("categoryTabsScroll");
    template = document.getElementById("channelCardTemplate");

    loadFavorites();
    var savedCategory = window.IptvData.storageGet(CATEGORY_KEY, "all");
    state.category = typeof savedCategory === "string" ? savedCategory : "all";

    window.IptvData.registerServiceWorker();
    setupInstallButton();
    bindFilters();
    showSkeletons();
    renderRecent();

    if (window.IptvPlaylists) {
      window.IptvPlaylists.init(document.getElementById("playlistManagerRoot"));
    }

    var catalogPromise = window.IptvData.loadOptionalJson("data/catalog.json");
    var statusPromise = window.IptvData.loadOptionalJson("reports/stream-status.json");
    var healthPromise = window.IptvData.loadOptionalJson("reports/health-report.json");
    var epgPromise = window.IptvData.loadOptionalJson("reports/epg-report.json");
    var deploymentPromise = window.IptvData.loadOptionalJson("data/deployment.json");

    Promise.all([catalogPromise, statusPromise, healthPromise, epgPromise, deploymentPromise]).then(function (results) {
      window.__iptvMeta = {
        catalog: results[0],
        status: results[1],
        health: results[2],
        epg: results[3],
        deployment: results[4],
      };
    }).catch(function () {});

    window.IptvData.loadChannels().then(function (channels) {
      state.channels = channels;
      populateFilters();
      populateTabs();
      syncTabs();
      applyFilters();
      renderChannels();
      renderHero(window.__iptvMeta && window.__iptvMeta.catalog);
      renderCountries();
      renderCategories();
      renderRecent();

      if (window.IptvGuide) {
        // Lazy: guide data loads when the section nears the viewport.
        window.IptvGuide.init(document.getElementById("guideRoot"), channels);
      }

      Promise.all([catalogPromise, statusPromise, healthPromise, epgPromise, deploymentPromise]).then(function (results) {
        renderDashboard(results[0], results[1], results[2], results[3], results[4]);
        renderHero(results[0]);
      }).catch(function () {
        renderDashboard(null, null, null, null, null);
      });

      if (window.IptvVerify) {
        window.IptvVerify.annotateCards(channels).catch(function () {});
      }
    }).catch(function (error) {
      grid.textContent = "";
      var message = el("p", "empty-msg", "Could not load the channel catalog (" + error.message + "). Please check your connection and reload.");
      grid.appendChild(message);
      if (resultCountEl) resultCountEl.textContent = "Load failed";
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
