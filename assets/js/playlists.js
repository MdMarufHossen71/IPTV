/* Local playlist manager.
 *
 * Playlists live only in this browser's localStorage. Import supports
 * .m3u/.m3u8 files and pasted URLs where the remote server permits CORS;
 * when CORS blocks a URL import the failure is shown honestly and no
 * third-party proxy is used. Export generates a standard M3U download.
 */
(function (global) {
  "use strict";

  var STORAGE_KEY = "iptv_playlists_v1";
  var MAX_ITEMS = 2000;
  var MAX_IMPORT_BYTES = 5 * 1024 * 1024;

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function uid() {
    return "pl-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8);
  }

  function defaultState() {
    return {
      playlists: [{ id: uid(), name: "My Playlist", createdAt: new Date().toISOString(), items: [] }],
      activeId: null,
    };
  }

  function loadState() {
    var state = global.IptvData.storageGet(STORAGE_KEY, null);
    if (!state || !Array.isArray(state.playlists) || !state.playlists.length) {
      state = defaultState();
      state.activeId = state.playlists[0].id;
      saveState(state);
      return state;
    }
    if (!state.activeId || !state.playlists.some(function (p) { return p.id === state.activeId; })) {
      state.activeId = state.playlists[0].id;
    }
    return state;
  }

  function saveState(state) {
    return global.IptvData.storageSet(STORAGE_KEY, state);
  }

  function activePlaylist(state) {
    return state.playlists.filter(function (p) { return p.id === state.activeId; })[0] || state.playlists[0];
  }

  function parseAttr(text, name) {
    var match = text.match(new RegExp(name + '="([^"]*)"'));
    return match ? match[1] : "";
  }

  function parseM3uText(text) {
    var result = { entries: [], errors: [] };
    if (typeof text !== "string" || !text.trim()) {
      result.errors.push("The playlist is empty.");
      return result;
    }
    if (text.length > MAX_IMPORT_BYTES) {
      result.errors.push("This playlist is larger than the 5 MB import limit.");
      return result;
    }
    var clean = text.replace(/^\ufeff/, "");
    var lines = clean.split(/\r\n|\r|\n/);
    var pending = null;
    var group = "";
    lines.forEach(function (rawLine, index) {
      var line = rawLine.trim();
      if (!line) return;
      if (line.toUpperCase().startsWith("#EXTM3U")) return;
      if (line.toUpperCase().startsWith("#EXTINF")) {
        var comma = line.indexOf(",");
        var name = comma >= 0 ? line.slice(comma + 1).trim() : "";
        pending = {
          name: name || parseAttr(line, "tvg-name") || "Unnamed channel",
          group: parseAttr(line, "group-title") || group || "General",
          logo: parseAttr(line, "tvg-logo") || "",
        };
        return;
      }
      if (line.toUpperCase().startsWith("#EXTGRP:")) {
        group = line.slice(line.indexOf(":") + 1).trim();
        return;
      }
      if (line.startsWith("#")) return;
      if (!pending) {
        result.errors.push("Line " + (index + 1) + ": URL without channel info was skipped.");
        return;
      }
      var url = line.replace(/^["']|["']$/g, "");
      if (!global.IptvData.isSafeHttpUrl(url)) {
        result.errors.push("Line " + (index + 1) + ": unsupported or invalid URL was skipped.");
        pending = null;
        return;
      }
      if (result.entries.length >= MAX_ITEMS) {
        result.errors.push("Import stopped at " + MAX_ITEMS + " entries.");
        return;
      }
      result.entries.push({ name: pending.name, url: url, group: pending.group, logo: pending.logo });
      pending = null;
    });
    if (pending) result.errors.push("A channel entry had no stream URL and was skipped.");
    return result;
  }

  function generateM3u(playlist) {
    var lines = ["#EXTM3U"];
    (playlist.items || []).forEach(function (item) {
      var name = String(item.name || "Channel").replace(/[\r\n"]/g, " ").trim();
      var group = String(item.group || "General").replace(/[\r\n"]/g, " ").trim();
      var logo = global.IptvData.isSafeHttpUrl(item.logo) ? String(item.logo).replace(/"/g, "") : "";
      lines.push(
        '#EXTINF:-1 tvg-name="' + name + '" tvg-logo="' + logo + '" group-title="' + group + '",' + name
      );
      lines.push(String(item.url));
    });
    return lines.join("\n") + "\n";
  }

  function findDuplicates(items) {
    var seen = new Set();
    var duplicates = 0;
    items.forEach(function (item) {
      if (seen.has(item.url)) duplicates += 1;
      seen.add(item.url);
    });
    return duplicates;
  }

  function validateItems(items) {
    var invalid = 0;
    items.forEach(function (item) {
      if (!global.IptvData.isSafeHttpUrl(item.url) || !item.name) invalid += 1;
    });
    return invalid;
  }

  function mergeEntries(playlist, entries) {
    var existing = new Set(playlist.items.map(function (item) { return item.url; }));
    var added = 0;
    var duplicates = 0;
    entries.forEach(function (entry) {
      if (existing.has(entry.url)) {
        duplicates += 1;
        return;
      }
      playlist.items.push(entry);
      existing.add(entry.url);
      added += 1;
    });
    return { added: added, duplicates: duplicates };
  }

  function downloadText(filename, text) {
    var blob = new Blob([text], { type: "audio/x-mpegurl;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  function init(root) {
    if (!root) return;
    var state = loadState();
    root.textContent = "";

    var wrap = el("div", "playlist-manager");
    var intro = el(
      "p",
      "muted-text",
      "Import your own M3U/M3U8 files or URLs, organise them into playlists, and play them in the built-in player. Everything stays in this browser — nothing is uploaded."
    );
    wrap.appendChild(intro);

    /* Playlist controls */
    var controls = el("div", "pm-controls");
    var select = document.createElement("select");
    select.setAttribute("aria-label", "Active playlist");
    var newName = document.createElement("input");
    newName.type = "text";
    newName.placeholder = "New playlist name";
    newName.setAttribute("aria-label", "New playlist name");
    var createBtn = el("button", "btn btn-inline-ghost", "Create playlist");
    var renameBtn = el("button", "btn btn-inline-ghost", "Rename");
    var deleteBtn = el("button", "btn btn-inline-ghost danger", "Delete");
    controls.appendChild(select);
    controls.appendChild(newName);
    controls.appendChild(createBtn);
    controls.appendChild(renameBtn);
    controls.appendChild(deleteBtn);
    wrap.appendChild(controls);

    /* Import controls */
    var importBox = el("div", "pm-import");
    var fileLabel = el("label", "btn btn-watch btn-inline", "Import .m3u file");
    var fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.accept = ".m3u,.m3u8,.txt,text/plain";
    fileInput.hidden = true;
    fileLabel.appendChild(fileInput);
    var urlInput = document.createElement("input");
    urlInput.type = "url";
    urlInput.placeholder = "https://example.com/playlist.m3u";
    urlInput.setAttribute("aria-label", "Playlist URL to import");
    var urlBtn = el("button", "btn btn-inline-ghost", "Import from URL");
    importBox.appendChild(fileLabel);
    importBox.appendChild(urlInput);
    importBox.appendChild(urlBtn);
    wrap.appendChild(importBox);

    /* Add single */
    var addBox = el("div", "pm-import");
    var addName = document.createElement("input");
    addName.type = "text";
    addName.placeholder = "Channel name";
    addName.setAttribute("aria-label", "Channel name");
    var addUrl = document.createElement("input");
    addUrl.type = "url";
    addUrl.placeholder = "Stream URL (https://…/index.m3u8)";
    addUrl.setAttribute("aria-label", "Stream URL");
    var addGroup = document.createElement("input");
    addGroup.type = "text";
    addGroup.placeholder = "Group (optional)";
    addGroup.setAttribute("aria-label", "Group");
    var addBtn = el("button", "btn btn-inline-ghost", "Add channel");
    addBox.appendChild(addName);
    addBox.appendChild(addUrl);
    addBox.appendChild(addGroup);
    addBox.appendChild(addBtn);
    wrap.appendChild(addBox);

    var message = el("p", "pm-message", "");
    message.setAttribute("role", "status");
    wrap.appendChild(message);

    var searchInput = document.createElement("input");
    searchInput.type = "search";
    searchInput.placeholder = "Search this playlist…";
    searchInput.setAttribute("aria-label", "Search this playlist");
    wrap.appendChild(searchInput);

    var stats = el("p", "muted-text pm-stats", "");
    wrap.appendChild(stats);

    var list = el("div", "pm-list");
    wrap.appendChild(list);

    var exportBtn = el("button", "btn btn-watch btn-inline", "Download active playlist (.m3u)");
    wrap.appendChild(exportBtn);

    root.appendChild(wrap);

    function setMessage(text, isError) {
      message.textContent = text || "";
      message.className = "pm-message" + (isError ? " error" : "");
    }

    function render() {
      select.textContent = "";
      state.playlists.forEach(function (playlist) {
        var option = document.createElement("option");
        option.value = playlist.id;
        option.textContent = playlist.name + " (" + playlist.items.length + ")";
        option.selected = playlist.id === state.activeId;
        select.appendChild(option);
      });
      var playlist = activePlaylist(state);
      var query = searchInput.value.trim().toLowerCase();
      var visible = playlist.items.filter(function (item) {
        if (!query) return true;
        return (item.name + " " + (item.group || "") + " " + item.url).toLowerCase().indexOf(query) !== -1;
      });
      stats.textContent =
        playlist.items.length +
        " channel(s) · " +
        findDuplicates(playlist.items) +
        " duplicate URL(s) · " +
        validateItems(playlist.items) +
        " invalid entr(ies)";

      list.textContent = "";
      if (!visible.length) {
        list.appendChild(el("p", "empty-msg", playlist.items.length ? "No channels match your search." : "This playlist is empty. Import a file or add a channel above."));
        return;
      }
      visible.forEach(function (item, visibleIndex) {
        var realIndex = playlist.items.indexOf(item);
        var row = el("div", "pm-item");
        var play = document.createElement("a");
        play.className = "pm-play";
        play.href =
          "player.html?custom=1&name=" +
          encodeURIComponent(item.name) +
          "&url=" +
          encodeURIComponent(item.url) +
          "&group=" +
          encodeURIComponent(item.group || "");
        play.textContent = "▶ " + item.name;
        var meta = el("span", "pm-meta", (item.group || "General") + " · " + safeHost(item.url));
        var removeBtn = el("button", "btn btn-inline-ghost danger", "Remove");
        removeBtn.addEventListener("click", function () {
          playlist.items.splice(realIndex, 1);
          saveState(state);
          render();
          setMessage("Removed “" + item.name + "”.");
        });
        row.appendChild(play);
        row.appendChild(meta);
        row.appendChild(removeBtn);
        list.appendChild(row);
        void visibleIndex;
      });
    }

    function safeHost(url) {
      try {
        return new URL(url).host;
      } catch (err) {
        return "invalid URL";
      }
    }

    function importText(text, sourceLabel) {
      var parsed = parseM3uText(text);
      var playlist = activePlaylist(state);
      var merged = mergeEntries(playlist, parsed.entries);
      saveState(state);
      render();
      var parts = [
        "Imported " + merged.added + " channel(s) from " + sourceLabel + ".",
      ];
      if (merged.duplicates) parts.push(merged.duplicates + " duplicate URL(s) skipped.");
      if (parsed.errors.length) parts.push(parsed.errors.slice(0, 3).join(" "));
      setMessage(parts.join(" "), parsed.errors.length > 0 && merged.added === 0);
    }

    select.addEventListener("change", function () {
      state.activeId = select.value;
      saveState(state);
      render();
    });

    createBtn.addEventListener("click", function () {
      var name = newName.value.trim() || "Playlist " + (state.playlists.length + 1);
      var playlist = { id: uid(), name: name.slice(0, 80), createdAt: new Date().toISOString(), items: [] };
      state.playlists.push(playlist);
      state.activeId = playlist.id;
      newName.value = "";
      saveState(state);
      render();
      setMessage("Created playlist “" + playlist.name + "”.");
    });

    renameBtn.addEventListener("click", function () {
      var playlist = activePlaylist(state);
      var name = newName.value.trim();
      if (!name) {
        setMessage("Type a new name above, then click Rename.", true);
        return;
      }
      playlist.name = name.slice(0, 80);
      newName.value = "";
      saveState(state);
      render();
      setMessage("Renamed to “" + playlist.name + "”.");
    });

    deleteBtn.addEventListener("click", function () {
      if (state.playlists.length <= 1) {
        setMessage("Keep at least one playlist.", true);
        return;
      }
      var playlist = activePlaylist(state);
      state.playlists = state.playlists.filter(function (p) { return p.id !== playlist.id; });
      state.activeId = state.playlists[0].id;
      saveState(state);
      render();
      setMessage("Deleted playlist “" + playlist.name + "”.");
    });

    fileInput.addEventListener("change", function () {
      var file = fileInput.files && fileInput.files[0];
      fileInput.value = "";
      if (!file) return;
      if (file.size > MAX_IMPORT_BYTES) {
        setMessage("That file is larger than the 5 MB import limit.", true);
        return;
      }
      file.text().then(function (text) {
        importText(text, "file “" + file.name + "”");
      }).catch(function () {
        setMessage("Could not read that file.", true);
      });
    });

    urlBtn.addEventListener("click", function () {
      var url = urlInput.value.trim();
      if (!global.IptvData.isSafeHttpUrl(url)) {
        setMessage("Enter a valid http(s) playlist URL.", true);
        return;
      }
      setMessage("Fetching playlist…");
      fetch(url, { credentials: "omit" }).then(function (response) {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.text();
      }).then(function (text) {
        urlInput.value = "";
        importText(text, "URL");
      }).catch(function (err) {
        setMessage(
          "Could not import from that URL (" + err.message + "). Many playlist servers block cross-origin requests (CORS); download the file and use “Import .m3u file” instead. No proxy was used.",
          true
        );
      });
    });

    addBtn.addEventListener("click", function () {
      var name = addName.value.trim();
      var url = addUrl.value.trim();
      if (!name || !global.IptvData.isSafeHttpUrl(url)) {
        setMessage("Enter a channel name and a valid http(s) stream URL.", true);
        return;
      }
      var playlist = activePlaylist(state);
      var merged = mergeEntries(playlist, [
        { name: name.slice(0, 120), url: url, group: addGroup.value.trim() || "General", logo: "" },
      ]);
      saveState(state);
      render();
      if (merged.added) {
        addName.value = "";
        addUrl.value = "";
        addGroup.value = "";
        setMessage("Added “" + name + "”.");
      } else {
        setMessage("That URL is already in this playlist.", true);
      }
    });

    searchInput.addEventListener("input", render);

    exportBtn.addEventListener("click", function () {
      var playlist = activePlaylist(state);
      var slug = playlist.name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "playlist";
      downloadText(slug + ".m3u", generateM3u(playlist));
    });

    render();
  }

  global.IptvPlaylists = {
    init: init,
    parseM3uText: parseM3uText,
    generateM3u: generateM3u,
    findDuplicates: findDuplicates,
    validateItems: validateItems,
  };
})(window);
