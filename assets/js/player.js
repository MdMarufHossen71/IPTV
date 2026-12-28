/* Custom live player: hls.js with native-HLS fallback, ranked multi-stream
 * selection, automatic failover, manual source selection, keyboard
 * shortcuts, PiP/fullscreen, previous/next channel and related channels.
 *
 * Stream order: (1) user's manually chosen stream for this channel,
 * (2) last stream that played successfully, (3) catalog ranking
 * (verified health, trust, quality, latency). A stream that fails is not
 * retried endlessly in the same session; the next eligible stream is
 * tried automatically and the UI says which source was selected.
 */
(function () {
  "use strict";

  var MAX_ATTEMPTS_PER_STREAM = 2;
  var PREFERRED_KEY = "iptv_preferred_streams";
  var LAST_SUCCESS_KEY = "iptv_last_successful_streams";
  var VOLUME_KEY = "iptv_volume";
  var RECENT_KEY = "iptv_recent";

  var params = new URLSearchParams(window.location.search);
  var isCustom = params.get("custom") === "1";

  var videoEl = document.getElementById("livePlayer");
  var videoWrap = document.getElementById("videoWrap");
  var nameEl = document.getElementById("playerName");
  var descEl = document.getElementById("playerDesc");
  var catEl = document.getElementById("playerCat");
  var countryEl = document.getElementById("playerCountry");
  var langEl = document.getElementById("playerLang");
  var qualityEl = document.getElementById("playerQuality");
  var errorEl = document.getElementById("errorMsg");
  var statusEl = document.getElementById("streamStatusText");
  var relatedEl = document.getElementById("relatedList");
  var streamSelect = document.getElementById("streamSelect");
  var streamListEl = document.getElementById("streamList");
  var streamCountLabel = document.getElementById("streamCountLabel");
  var streamSourceInfo = document.getElementById("streamSourceInfo");
  var epgEl = document.getElementById("epgNowNext");

  var abortController = typeof AbortController !== "undefined" ? new AbortController() : null;
  function signal() {
    return abortController ? abortController.signal : undefined;
  }

  var hlsInstance = null;
  var channel = null;
  var allChannels = [];
  var channelIndex = -1;
  var orderedStreams = [];
  var currentStream = null;
  var attemptsByUrl = {};
  var failedUrls = new Set();
  var recoveriesByUrl = {};
  var destroyed = false;

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function storageMap(key) {
    var value = window.IptvData.storageGet(key, {});
    return value && typeof value === "object" && !Array.isArray(value) ? value : {};
  }

  function rememberPreferred(streamId) {
    if (!channel) return;
    var map = storageMap(PREFERRED_KEY);
    map[channel.id] = streamId;
    window.IptvData.storageSet(PREFERRED_KEY, map);
  }

  function rememberSuccess(stream) {
    if (!channel || !stream) return;
    var map = storageMap(LAST_SUCCESS_KEY);
    map[channel.id] = stream.stream_id;
    window.IptvData.storageSet(LAST_SUCCESS_KEY, map);
  }

  function pushRecent() {
    var raw = window.IptvData.storageGet(RECENT_KEY, []);
    var recent = (Array.isArray(raw) ? raw : []).filter(function (e) { return e.id !== channel.id; });
    recent.unshift({ id: channel.id, name: channel.name, watchedAt: new Date().toISOString() });
    window.IptvData.storageSet(RECENT_KEY, recent.slice(0, 12));
  }

  function setStatus(text) {
    statusEl.textContent = text || "";
  }

  function setError(text) {
    errorEl.textContent = text || "";
  }

  function isHlsStream(stream) {
    return stream.protocol === "hls" || stream.url.toLowerCase().indexOf(".m3u8") !== -1;
  }

  function describeStream(stream, index) {
    var parts = [];
    parts.push(stream.quality || stream.protocol || "stream");
    if (stream.source_name) parts.push(stream.source_name);
    else if (stream.source_repository) parts.push(stream.source_repository);
    if (stream.region && stream.region !== stream.quality) parts.push(stream.region);
    var status = stream.status || "unverified";
    if (typeof stream.latency_ms === "number") parts.push(stream.latency_ms + " ms");
    parts.push(status);
    return "Source " + (index + 1) + " — " + parts.join(" · ");
  }

  function orderStreams(streams) {
    var ranked = window.IptvData.sortStreams(streams.slice());
    if (!isCustom && channel) {
      var preferred = storageMap(PREFERRED_KEY)[channel.id];
      var lastSuccess = storageMap(LAST_SUCCESS_KEY)[channel.id];
      function promote(list, streamId) {
        if (!streamId) return list;
        var index = list.findIndex(function (s) { return s.stream_id === streamId; });
        if (index <= 0) return list;
        var promoted = list.slice();
        var item = promoted.splice(index, 1)[0];
        promoted.unshift(item);
        return promoted;
      }
      ranked = promote(ranked, lastSuccess);
      ranked = promote(ranked, preferred);
    }
    return ranked;
  }

  function renderStreamChoices() {
    streamSelect.textContent = "";
    streamListEl.textContent = "";
    if (streamCountLabel) {
      streamCountLabel.textContent = orderedStreams.length
        ? orderedStreams.length + (orderedStreams.length === 1 ? " stream" : " streams") + " available"
        : "";
    }
    orderedStreams.forEach(function (stream, index) {
      var option = document.createElement("option");
      option.value = stream.stream_id;
      option.textContent = describeStream(stream, index);
      streamSelect.appendChild(option);

      var row = el("button", "stream-row", "");
      row.type = "button";
      row.dataset.streamId = stream.stream_id;
      if (currentStream && currentStream.stream_id === stream.stream_id) row.classList.add("active");
      if (failedUrls.has(stream.url)) row.classList.add("failed");
      var label = el("span", "", describeStream(stream, index));
      var meta = el("span", "stream-meta", failedUrls.has(stream.url) ? "failed this session" : stream.status || "unverified");
      row.appendChild(label);
      row.appendChild(meta);
      row.addEventListener("click", function () {
        selectStreamManually(stream);
      }, { signal: signal() });
      streamListEl.appendChild(row);
    });
    if (currentStream) streamSelect.value = currentStream.stream_id;
  }

  function updateSourceInfo(stream) {
    if (!stream) {
      streamSourceInfo.textContent = "";
      return;
    }
    var bits = [];
    if (stream.source_name || stream.source_repository) {
      bits.push("Source: " + (stream.source_name || stream.source_repository));
    }
    if (stream.quality) bits.push("Quality: " + stream.quality);
    if (stream.trust) bits.push("Trust: " + stream.trust);
    if (typeof stream.latency_ms === "number") bits.push("Last check latency: " + stream.latency_ms + " ms");
    if (stream.last_checked) bits.push("Checked: " + String(stream.last_checked).replace("T", " ").slice(0, 16) + " UTC");
    streamSourceInfo.textContent = bits.join(" · ");
    qualityEl.textContent = stream.quality || "";
    qualityEl.style.display = stream.quality ? "" : "none";
  }

  function destroyHls() {
    if (hlsInstance) {
      try {
        hlsInstance.destroy();
      } catch (err) {
        /* already destroyed */
      }
      hlsInstance = null;
    }
  }

  function stopPlayback() {
    destroyHls();
    try {
      videoEl.pause();
    } catch (err) {}
    videoEl.removeAttribute("src");
    if (videoEl.load) {
      try { videoEl.load(); } catch (err) {}
    }
  }

  function nextEligibleStream() {
    for (var i = 0; i < orderedStreams.length; i++) {
      var candidate = orderedStreams[i];
      if (!failedUrls.has(candidate.url)) return candidate;
    }
    return null;
  }

  function failCurrentStream(reason) {
    if (destroyed || !currentStream) return;
    var failedUrl = currentStream.url;
    failedUrls.add(failedUrl);
    destroyHls();
    var fallback = nextEligibleStream();
    renderStreamChoices();
    if (fallback) {
      var index = orderedStreams.indexOf(fallback) + 1;
      setStatus("Automatic failover: switching to " + describeStream(fallback, index - 1) + " (" + reason + ").");
      setError("");
      playStream(fallback);
    } else {
      setStatus("");
      setError(
        "All " + orderedStreams.length + " stream source(s) for this channel are currently unavailable. " +
        "You can retry a source manually below, or try another channel."
      );
      updatePlayButton();
    }
  }

  function handleFatalHlsError(stream, data) {
    if (!data || !data.fatal) return;
    var url = stream.url;
    attemptsByUrl[url] = attemptsByUrl[url] || 0;
    var recoveries = recoveriesByUrl[url] || 0;

    if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR && recoveries < 1 && hlsInstance) {
      recoveriesByUrl[url] = recoveries + 1;
      setStatus("Network interruption — attempting to recover the same stream…");
      try {
        hlsInstance.startLoad();
        return;
      } catch (err) {}
    }
    if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR && recoveries < 1 && hlsInstance) {
      recoveriesByUrl[url] = recoveries + 1;
      setStatus("Playback interruption — attempting recovery…");
      try {
        hlsInstance.recoverMediaError();
        return;
      } catch (err) {}
    }
    attemptsByUrl[url] += 1;
    if (attemptsByUrl[url] < MAX_ATTEMPTS_PER_STREAM) {
      setStatus("Stream retry " + attemptsByUrl[url] + "/" + MAX_ATTEMPTS_PER_STREAM + "…");
      setTimeout(function () {
        if (!destroyed && currentStream && currentStream.url === url) playStream(stream);
      }, 1200);
      return;
    }
    failCurrentStream("stream error (" + (data.details || data.type || "fatal") + ")");
  }

  function playStream(stream) {
    if (destroyed || !stream) return;
    currentStream = stream;
    attemptsByUrl[stream.url] = attemptsByUrl[stream.url] || 0;
    setError("");
    setStatus("Connecting to " + describeStream(stream, orderedStreams.indexOf(stream)) + "…");
    updateSourceInfo(stream);
    renderStreamChoices();
    destroyHls();
    videoEl.removeAttribute("src");

    if (isHlsStream(stream) && typeof window.Hls !== "undefined" && window.Hls.isSupported()) {
      hlsInstance = new window.Hls({
        enableWorker: true,
        lowLatencyMode: false,
        backBufferLength: 30,
      });
      hlsInstance.loadSource(stream.url);
      hlsInstance.attachMedia(videoEl);
      hlsInstance.on(window.Hls.Events.MANIFEST_PARSED, function () {
        videoEl.play().catch(function () {
          setStatus("Stream loaded — press Play to start (browser autoplay policy).");
        });
      });
      hlsInstance.on(window.Hls.Events.LEVEL_SWITCHED, function (_event, data) {
        var levels = hlsInstance && hlsInstance.levels;
        var level = levels && data && typeof data.level === "number" ? levels[data.level] : null;
        if (level && level.height) {
          qualityEl.textContent = level.height >= 2160 ? "4K" : level.height + "p";
          qualityEl.style.display = "";
        }
      });
      hlsInstance.on(window.Hls.Events.ERROR, function (_event, data) {
        if (currentStream && currentStream.url === stream.url) handleFatalHlsError(stream, data);
      });
      return;
    }

    if (isHlsStream(stream) && videoEl.canPlayType("application/vnd.apple.mpegurl")) {
      videoEl.src = stream.url;
      videoEl.play().catch(function () {
        failCurrentStream("native playback could not start");
      });
      return;
    }

    if (!isHlsStream(stream)) {
      videoEl.src = stream.url;
      videoEl.play().catch(function () {
        failCurrentStream("direct playback could not start");
      });
      return;
    }

    failCurrentStream("HLS playback is not supported in this browser");
  }

  function selectStreamManually(stream) {
    if (!stream) return;
    rememberPreferred(stream.stream_id);
    failedUrls.delete(stream.url);
    attemptsByUrl[stream.url] = 0;
    recoveriesByUrl[stream.url] = 0;
    setStatus("Manual source selected: " + describeStream(stream, orderedStreams.indexOf(stream)) + ".");
    playStream(stream);
  }

  function updatePlayButton() {
    var playBtn = document.getElementById("playPauseBtn");
    playBtn.textContent = videoEl.paused ? "▶" : "⏸";
  }

  function formatClock(seconds) {
    if (!isFinite(seconds) || seconds < 0) return "LIVE";
    seconds = Math.floor(seconds);
    var h = Math.floor(seconds / 3600);
    var m = Math.floor((seconds % 3600) / 60);
    var s = seconds % 60;
    function pad(v) { return String(v).padStart(2, "0"); }
    return h > 0 ? h + ":" + pad(m) + ":" + pad(s) : pad(m) + ":" + pad(s);
  }

  function updateSeekUi() {
    var seek = document.getElementById("seekRange");
    var label = document.getElementById("timeLabel");
    var seekable = videoEl.seekable;
    var end = 0;
    try {
      if (seekable && seekable.length) end = seekable.end(seekable.length - 1);
    } catch (err) {}
    if (!end && isFinite(videoEl.duration)) end = videoEl.duration;
    if (end > 0) {
      seek.max = String(end);
      if (document.activeElement !== seek) seek.value = String(videoEl.currentTime || 0);
      label.textContent = formatClock(videoEl.currentTime) + " / " + formatClock(end);
    } else {
      label.textContent = "LIVE";
    }
  }

  function bindControls() {
    var playBtn = document.getElementById("playPauseBtn");
    var muteBtn = document.getElementById("muteBtn");
    var volumeRange = document.getElementById("volumeRange");
    var seekRange = document.getElementById("seekRange");
    var fullscreenBtn = document.getElementById("fullscreenBtn");
    var pipBtn = document.getElementById("pipBtn");
    var retryBtn = document.getElementById("retryBtn");
    var prevBtn = document.getElementById("prevBtn");
    var nextBtn = document.getElementById("nextBtn");

    var savedVolume = window.IptvData.storageGet(VOLUME_KEY, null);
    if (typeof savedVolume === "number") {
      videoEl.volume = Math.max(0, Math.min(1, savedVolume));
      volumeRange.value = String(videoEl.volume);
    }

    playBtn.addEventListener("click", function () {
      if (videoEl.paused) {
        videoEl.play().catch(function () {});
      } else {
        videoEl.pause();
      }
    }, { signal: signal() });

    muteBtn.addEventListener("click", function () {
      videoEl.muted = !videoEl.muted;
      muteBtn.textContent = videoEl.muted ? "🔇" : "🔊";
    }, { signal: signal() });

    volumeRange.addEventListener("input", function () {
      videoEl.volume = Number(volumeRange.value);
      videoEl.muted = videoEl.volume === 0;
      muteBtn.textContent = videoEl.muted ? "🔇" : "🔊";
      window.IptvData.storageSet(VOLUME_KEY, videoEl.volume);
    }, { signal: signal() });

    seekRange.addEventListener("input", function () {
      var seekable = videoEl.seekable;
      var end = 0;
      try {
        if (seekable && seekable.length) end = seekable.end(seekable.length - 1);
      } catch (err) {}
      if (!end && isFinite(videoEl.duration)) end = videoEl.duration;
      var target = Number(seekRange.value);
      if (end > 0 && target <= end) {
        try { videoEl.currentTime = target; } catch (err) {}
      }
    }, { signal: signal() });

    fullscreenBtn.addEventListener("click", function () {
      toggleFullscreen();
    }, { signal: signal() });

    pipBtn.addEventListener("click", function () {
      togglePip();
    }, { signal: signal() });

    retryBtn.addEventListener("click", function () {
      if (!currentStream) {
        var first = nextEligibleStream() || orderedStreams[0];
        if (first) playStream(first);
        return;
      }
      failedUrls.delete(currentStream.url);
      attemptsByUrl[currentStream.url] = 0;
      recoveriesByUrl[currentStream.url] = 0;
      setStatus("Retrying selected stream…");
      playStream(currentStream);
    }, { signal: signal() });

    prevBtn.addEventListener("click", function () { goToChannel(-1); }, { signal: signal() });
    nextBtn.addEventListener("click", function () { goToChannel(1); }, { signal: signal() });

    streamSelect.addEventListener("change", function () {
      var stream = orderedStreams.filter(function (s) { return s.stream_id === streamSelect.value; })[0];
      if (stream) selectStreamManually(stream);
    }, { signal: signal() });

    videoEl.addEventListener("playing", function () {
      setStatus("Playing — " + (currentStream ? describeStream(currentStream, orderedStreams.indexOf(currentStream)) : ""));
      setError("");
      rememberSuccess(currentStream);
      updatePlayButton();
    }, { signal: signal() });
    videoEl.addEventListener("pause", updatePlayButton, { signal: signal() });
    videoEl.addEventListener("waiting", function () {
      setStatus("Buffering…");
    }, { signal: signal() });
    videoEl.addEventListener("playing", updateSeekUi, { signal: signal() });
    videoEl.addEventListener("timeupdate", updateSeekUi, { signal: signal() });
    videoEl.addEventListener("loadedmetadata", updateSeekUi, { signal: signal() });
    videoEl.addEventListener("error", function () {
      if (currentStream && !hlsInstance) {
        failCurrentStream("media error");
      }
    }, { signal: signal() });

    document.addEventListener("keydown", function (event) {
      var target = event.target;
      var tag = target && target.tagName;
      if (tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA" || (target && target.isContentEditable)) return;
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      switch (event.key) {
        case " ":
        case "k":
          event.preventDefault();
          if (videoEl.paused) videoEl.play().catch(function () {});
          else videoEl.pause();
          break;
        case "m":
          videoEl.muted = !videoEl.muted;
          muteBtn.textContent = videoEl.muted ? "🔇" : "🔊";
          break;
        case "f":
          toggleFullscreen();
          break;
        case "p":
          togglePip();
          break;
        case "ArrowUp":
          event.preventDefault();
          videoEl.volume = Math.min(1, videoEl.volume + 0.1);
          volumeRange.value = String(videoEl.volume);
          break;
        case "ArrowDown":
          event.preventDefault();
          videoEl.volume = Math.max(0, videoEl.volume - 0.1);
          volumeRange.value = String(videoEl.volume);
          break;
        case "[":
          goToChannel(-1);
          break;
        case "]":
          goToChannel(1);
          break;
        default:
          break;
      }
    }, { signal: signal() });

    window.addEventListener("pagehide", cleanup, { signal: signal() });
  }

  function toggleFullscreen() {
    var target = videoWrap;
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(function () {});
      return;
    }
    if (target.requestFullscreen) {
      target.requestFullscreen().catch(function () {});
    } else if (videoEl.webkitEnterFullscreen) {
      videoEl.webkitEnterFullscreen();
    }
  }

  function togglePip() {
    if (document.pictureInPictureElement) {
      document.exitPictureInPicture().catch(function () {});
      return;
    }
    if (videoEl.requestPictureInPicture) {
      videoEl.requestPictureInPicture().catch(function () {
        setStatus("Picture-in-picture is not available for this stream/browser.");
      });
    } else {
      setStatus("Picture-in-picture is not supported in this browser.");
    }
  }

  function goToChannel(direction) {
    if (isCustom || !allChannels.length || channelIndex < 0) return;
    var nextIndex = (channelIndex + direction + allChannels.length) % allChannels.length;
    window.location.href = "player.html?id=" + encodeURIComponent(allChannels[nextIndex].id);
  }

  function cleanup() {
    destroyed = true;
    stopPlayback();
    if (abortController) abortController.abort();
  }

  function renderRelated(catalog, current) {
    relatedEl.textContent = "";
    if (isCustom) {
      relatedEl.appendChild(el("p", "muted-text", "This is your own playlist stream. Open the channel directory to browse catalog channels."));
      return;
    }
    var sameCategory = catalog.filter(function (c) {
      return c.id !== current.id && (c.categories || []).some(function (cat) {
        return (current.categories || []).indexOf(cat) !== -1;
      });
    });
    var sameCountry = catalog.filter(function (c) {
      return c.id !== current.id && c.country && c.country === current.country;
    });
    var merged = [];
    var seen = new Set();
    sameCategory.concat(sameCountry).forEach(function (c) {
      if (!seen.has(c.id)) {
        seen.add(c.id);
        merged.push(c);
      }
    });
    var related = merged.slice(0, 12);
    if (!related.length) {
      relatedEl.appendChild(el("p", "muted-text", "No related channels."));
      return;
    }
    related.forEach(function (relatedChannel) {
      var item = el("button", "related-item", "");
      item.type = "button";
      if (relatedChannel.logo && window.IptvData.isSafeHttpUrl(relatedChannel.logo)) {
        var logo = el("img", "related-logo");
        logo.src = relatedChannel.logo;
        logo.alt = "";
        logo.loading = "lazy";
        logo.addEventListener("error", function () { logo.style.display = "none"; }, { once: true, signal: signal() });
        item.appendChild(logo);
      }
      item.appendChild(el("span", "related-name", relatedChannel.name));
      item.addEventListener("click", function () {
        window.location.href = "player.html?id=" + encodeURIComponent(relatedChannel.id);
      }, { signal: signal() });
      relatedEl.appendChild(item);
    });
  }

  function loadEpgNowNext() {
    if (isCustom || !channel || !channel.tvg_id) return;
    window.IptvData.loadOptionalJson("data/epg.json").then(function (epg) {
      if (destroyed || !epg || !epg.channels) return;
      var entry = epg.channels[channel.tvg_id];
      if (!entry || !entry.programmes || !entry.programmes.length) {
        epgEl.textContent = "No programme guide data is published for this channel.";
        return;
      }
      var now = Date.now();
      var current = null;
      var next = null;
      entry.programmes.forEach(function (programme) {
        var start = new Date(programme.start).getTime();
        var end = new Date(programme.end).getTime();
        if (now >= start && now < end) current = programme;
        if (!next && start > now) next = programme;
      });
      var text = "";
      if (current) text += "Now: " + current.title + ". ";
      if (next) text += "Next: " + next.title + " (" + String(next.start).replace("T", " ").slice(0, 16) + " UTC).";
      epgEl.textContent = text || "Programme guide is available in the TV Guide section.";
    }).catch(function () {});
  }

  function setChannelInfo() {
    nameEl.textContent = channel.name;
    descEl.textContent = channel.description || "";
    catEl.textContent = channel.category || "";
    countryEl.textContent = channel.country_name || channel.country || "";
    langEl.textContent = channel.language || (channel.languages || []).join(", ");
    document.title = channel.name + " — IPTV Player";
  }

  function initCustom() {
    var url = params.get("url") || "";
    var customName = params.get("name") || "Custom stream";
    var group = params.get("group") || "";
    if (!window.IptvData.isSafeHttpUrl(url)) {
      nameEl.textContent = "Invalid custom stream";
      setError("This custom stream URL is missing or unsupported. Add a valid http(s) M3U8/media URL in the Playlist Manager.");
      return;
    }
    channel = window.IptvData.normalizeChannel({
      id: "custom-stream",
      name: customName,
      category: group || "Custom playlist",
      streams: [{ url: url, stream_id: "custom-stream::0", source_name: "Your playlist", protocol: url.toLowerCase().indexOf(".m3u8") !== -1 ? "hls" : "direct" }],
      url: url,
      fallback_urls: [],
    });
    orderedStreams = channel.streams;
    setChannelInfo();
    descEl.textContent = "Your own playlist stream, stored only in this browser. It is not part of the published catalog.";
    document.getElementById("prevBtn").style.display = "none";
    document.getElementById("nextBtn").style.display = "none";
    document.getElementById("relatedPanel").style.display = "none";
    renderRelated([], channel);
    bindControls();
    if (orderedStreams.length) playStream(orderedStreams[0]);
    else setError("No playable stream URL was found.");
  }

  function init() {
    window.IptvData.registerServiceWorker();
    if (isCustom) {
      initCustom();
      return;
    }
    var channelId = params.get("id");
    window.IptvData.loadChannels().then(function (channels) {
      if (destroyed) return;
      allChannels = channels;
      channel = channels.filter(function (c) { return c.id === channelId; })[0] || channels[0] || null;
      if (!channel) {
        nameEl.textContent = "Channel not found";
        setError("No channels are available in the catalog right now.");
        return;
      }
      channelIndex = allChannels.findIndex(function (c) { return c.id === channel.id; });
      orderedStreams = orderStreams(channel.streams);
      setChannelInfo();
      bindControls();
      renderRelated(channels, channel);
      loadEpgNowNext();
      pushRecent();
      var credits = (channel.sources || []).filter(Boolean);
      if (credits.length) {
        descEl.textContent =
          (channel.description ? channel.description + " " : "") + "Sources: " + credits.join(", ") + ".";
      }
      if (channel.official_website && window.IptvData.isSafeHttpUrl(channel.official_website)) {
        var siteLink = document.createElement("a");
        siteLink.href = channel.official_website;
        siteLink.target = "_blank";
        siteLink.rel = "noopener";
        siteLink.textContent = "Official website";
        descEl.appendChild(document.createTextNode(" "));
        descEl.appendChild(siteLink);
      }

      // Refresh per-stream health labels from the published monitor report.
      if (window.IptvData.loadOptionalJson) {
        window.IptvData.loadOptionalJson("reports/stream-status.json").then(function (report) {
          if (destroyed || !report || !report.streams) return;
          orderedStreams.forEach(function (stream) {
            var entry = report.streams[stream.url];
            if (entry) {
              if (entry.status) stream.status = entry.status;
              if (typeof entry.latency_ms === "number") stream.latency_ms = entry.latency_ms;
            }
          });
          orderedStreams = orderStreams(orderedStreams);
          renderStreamChoices();
        }).catch(function () {});
      }

      if (orderedStreams.length) {
        playStream(orderedStreams[0]);
      } else {
        setError("This channel has no playable stream URLs in the current catalog.");
      }
    }).catch(function (error) {
      nameEl.textContent = "Could not load player";
      setError("Failed to load the channel catalog: " + error.message);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
