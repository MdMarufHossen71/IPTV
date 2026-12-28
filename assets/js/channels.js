/* Data loading + backward-compatible channel normalization.
 *
 * Current catalogs (schema v3) carry a streams[] array (one-to-many).
 * Legacy catalogs only had url + fallback_urls. normalizeChannel()
 * upgrades either shape to the same in-memory form so the UI never breaks
 * during migration, while url/fallback_urls remain available for any
 * older consumer.
 */
(function (global) {
  "use strict";

  var STREAM_STATUS_RANK = {
    playable: 0,
    hls_valid: 1,
    reachable: 2,
    unverified: 3,
    geo_restricted: 4,
    unsupported: 5,
    broken: 6,
  };
  var TRUST_RANK = { official: 0, fast: 1, community: 2, unknown: 3 };
  var QUALITY_RANK = { "4K": 0, "1080p": 1, "720p": 2, "576p": 3, "480p": 4, "360p": 5, SD: 6 };

  function storageGet(key, fallback) {
    try {
      var raw = global.localStorage.getItem(key);
      if (raw === null || raw === undefined) return fallback;
      return JSON.parse(raw);
    } catch (err) {
      return fallback;
    }
  }

  function storageSet(key, value) {
    try {
      global.localStorage.setItem(key, JSON.stringify(value));
      return true;
    } catch (err) {
      return false;
    }
  }

  function storageRemove(key) {
    try {
      global.localStorage.removeItem(key);
    } catch (err) {
      /* storage unavailable; nothing to do */
    }
  }

  function isSafeHttpUrl(value) {
    if (typeof value !== "string" || !value) return false;
    try {
      var parsed = new URL(value, global.location.href);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch (err) {
      return false;
    }
  }

  function streamRank(stream, index) {
    var statusRank = STREAM_STATUS_RANK[stream.status] !== undefined ? STREAM_STATUS_RANK[stream.status] : 3;
    var trustRank = TRUST_RANK[stream.trust] !== undefined ? TRUST_RANK[stream.trust] : 3;
    var qualityRank = QUALITY_RANK[stream.quality] !== undefined ? QUALITY_RANK[stream.quality] : 7;
    var latency = typeof stream.latency_ms === "number" ? stream.latency_ms : 100000;
    var pinnedPenalty = stream.pinned ? -1 : 0;
    return [pinnedPenalty, statusRank, trustRank, qualityRank, latency, index];
  }

  function compareStreamRank(a, b) {
    for (var i = 0; i < a.length; i++) {
      if (a[i] !== b[i]) return a[i] - b[i];
    }
    return 0;
  }

  function sortStreams(streams) {
    return streams
      .map(function (stream, index) {
        return { stream: stream, key: streamRank(stream, index) };
      })
      .sort(function (a, b) {
        return compareStreamRank(a.key, b.key);
      })
      .map(function (entry) {
        return entry.stream;
      });
  }

  function normalizeStream(raw, channel, index) {
    if (!raw || typeof raw !== "object") return null;
    var url = String(raw.url || "");
    if (!isSafeHttpUrl(url)) return null;
    return {
      stream_id: String(raw.stream_id || channel.id + "::" + index),
      url: url,
      source_repository: String(raw.source_repository || channel.source || ""),
      source_name: String(raw.source_name || raw.source || channel.source_credit || ""),
      source_url: String(raw.source_url || channel.source_url || ""),
      quality: String(raw.quality || ""),
      resolution: String(raw.resolution || ""),
      language: String(raw.language || channel.language || ""),
      languages: Array.isArray(raw.languages) ? raw.languages : [],
      region: String(raw.region || raw.feed_id || raw.feed || ""),
      feed_id: String(raw.feed_id || raw.feed || ""),
      protocol: String(raw.protocol || (url.toLowerCase().includes(".m3u8") ? "hls" : "direct")),
      priority: typeof raw.priority === "number" ? raw.priority : 0,
      status: String(raw.status || "unverified"),
      verification_level: String(raw.verification_level || "none"),
      latency_ms: typeof raw.latency_ms === "number" ? raw.latency_ms : null,
      last_checked: raw.last_checked || null,
      last_successful_check: raw.last_successful_check || null,
      failure_count: typeof raw.failure_count === "number" ? raw.failure_count : 0,
      first_discovered: raw.first_discovered || null,
      last_seen: raw.last_seen || null,
      trust: String(raw.trust || channel.stream_trust || "unknown"),
      labels: Array.isArray(raw.labels) ? raw.labels : [],
      pinned: Boolean(raw.pinned),
      stale: Boolean(raw.stale),
      sources: Array.isArray(raw.sources) ? raw.sources : [],
    };
  }

  function normalizeChannel(raw) {
    if (!raw || typeof raw !== "object" || !raw.id) return null;
    var channel = Object.assign({}, raw);
    channel.name = String(raw.name || raw.id);
    channel.alt_names = Array.isArray(raw.alt_names) ? raw.alt_names : [];
    channel.alternate_names = Array.isArray(raw.alternate_names) ? raw.alternate_names : channel.alt_names;
    channel.categories = Array.isArray(raw.categories) && raw.categories.length ? raw.categories : [raw.category || "General"];
    channel.category = String(raw.category || channel.categories[0] || "General");
    channel.languages = Array.isArray(raw.languages) ? raw.languages : raw.language ? [raw.language] : [];
    channel.language = String(raw.language || channel.languages[0] || "");
    channel.country = String(raw.country || "");
    channel.country_name = String(raw.country_name || channel.country || "");

    var streams = [];
    if (Array.isArray(raw.streams) && raw.streams.length) {
      raw.streams.forEach(function (stream, index) {
        var normalized = normalizeStream(stream, channel, index);
        if (normalized) streams.push(normalized);
      });
    }
    if (!streams.length) {
      var legacyUrls = [];
      if (raw.url) legacyUrls.push(raw.url);
      if (Array.isArray(raw.fallback_urls)) legacyUrls = legacyUrls.concat(raw.fallback_urls);
      legacyUrls.forEach(function (url, index) {
        var normalized = normalizeStream({ url: url, quality: index === 0 ? raw.quality || "" : "" }, channel, index);
        if (normalized) streams.push(normalized);
      });
    }
    // De-duplicate by URL while keeping the first (highest-ranked) record.
    var seen = new Set();
    streams = streams.filter(function (stream) {
      if (seen.has(stream.url)) return false;
      seen.add(stream.url);
      return true;
    });
    streams = sortStreams(streams);
    channel.streams = streams;
    channel.stream_count = streams.length;
    if (streams.length) {
      channel.url = streams[0].url;
      channel.fallback_urls = streams.slice(1).map(function (s) {
        return s.url;
      });
      channel.preferred_stream_id = streams[0].stream_id;
    }
    channel.channel_availability =
      raw.channel_availability && typeof raw.channel_availability === "object"
        ? raw.channel_availability
        : { status: raw.status === "live" ? "available" : raw.status || "unverified", total_streams: streams.length };
    channel.status = String(raw.status || "unverified");
    return channel;
  }

  function normalizeChannels(list) {
    if (!Array.isArray(list)) return [];
    var output = [];
    list.forEach(function (raw) {
      var channel = normalizeChannel(raw);
      if (channel && channel.streams.length) output.push(channel);
    });
    return output;
  }

  function fetchJson(url) {
    return fetch(url, { credentials: "same-origin" }).then(function (response) {
      if (!response.ok) throw new Error("HTTP " + response.status + " while loading " + url);
      return response.json();
    });
  }

  var channelsPromise = null;
  function loadChannels() {
    if (!channelsPromise) {
      channelsPromise = fetchJson("channels.json").then(normalizeChannels);
    }
    return channelsPromise;
  }

  function loadOptionalJson(url) {
    return fetchJson(url).catch(function () {
      return null;
    });
  }

  function registerServiceWorker() {
    if (!("serviceWorker" in navigator)) return;
    window.addEventListener("load", function () {
      navigator.serviceWorker.register("sw.js").catch(function () {
        /* PWA is progressive enhancement; the site works without it. */
      });
    });
  }

  global.IptvData = {
    loadChannels: loadChannels,
    loadOptionalJson: loadOptionalJson,
    fetchJson: fetchJson,
    normalizeChannel: normalizeChannel,
    normalizeChannels: normalizeChannels,
    sortStreams: sortStreams,
    storageGet: storageGet,
    storageSet: storageSet,
    storageRemove: storageRemove,
    isSafeHttpUrl: isSafeHttpUrl,
    registerServiceWorker: registerServiceWorker,
  };
})(window);
