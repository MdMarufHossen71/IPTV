/* Stream-status display backed by the published health reports.
 *
 * The previous version of this file probed every stream from the visitor's
 * browser with mode:"no-cors" and treated any opaque response as success.
 * That was unreliable (CORS/opaque responses prove nothing about playback)
 * and is removed. Health now comes from the server-side GitHub Actions
 * checker (scripts/check_streams.py), published as
 * reports/stream-status.json. Browsers only *display* that evidence; they
 * do not claim to verify third-party streams themselves.
 */
(function (global) {
  "use strict";

  var reportPromise = null;
  var healthByUrl = {};

  function loadHealthReport() {
    if (!reportPromise) {
      reportPromise = global.IptvData.loadOptionalJson("reports/stream-status.json").then(function (report) {
        healthByUrl = {};
        if (report && report.streams && typeof report.streams === "object") {
          Object.keys(report.streams).forEach(function (url) {
            healthByUrl[url] = report.streams[url];
            var entry = report.streams[url];
            if (entry && entry.stream_id) healthByUrl[entry.stream_id] = entry;
          });
        }
        return report;
      });
    }
    return reportPromise;
  }

  function healthForStream(stream) {
    if (!stream) return null;
    return healthByUrl[stream.url] || healthByUrl[stream.stream_id] || null;
  }

  function availabilityLabel(status) {
    switch (status) {
      case "available":
        return "Available";
      case "offline":
        return "Offline";
      case "degraded":
        return "Degraded";
      default:
        return "Unverified";
    }
  }

  function dotClassForChannel(channel) {
    var status = channel.channel_availability && channel.channel_availability.status;
    if (status === "available") return "live";
    if (status === "offline") return "dead";
    if (status === "degraded") return "degraded";
    return "";
  }

  /* Annotate already-rendered cards with report-backed status dots.
   * If no report exists yet, dots stay neutral ("unverified") instead of
   * inventing a live result. */
  function annotateCards(channels) {
    return loadHealthReport().then(function () {
      var byId = {};
      (channels || []).forEach(function (channel) {
        byId[channel.id] = channel;
      });
      document.querySelectorAll("[data-channel-id]").forEach(function (card) {
        var channel = byId[card.getAttribute("data-channel-id")];
        var dot = card.querySelector(".status-dot");
        if (!channel || !dot) return;
        dot.className = "status-dot " + dotClassForChannel(channel);
        dot.title =
          availabilityLabel(channel.channel_availability && channel.channel_availability.status) +
          " · " +
          channel.stream_count +
          " stream(s)";
      });
    });
  }

  /* Backward-compatible name used by the old app: previously this probed
   * streams in the browser. It now only applies the published report. */
  function startStreamVerification(channels) {
    return annotateCards(channels);
  }

  global.IptvVerify = {
    loadHealthReport: loadHealthReport,
    healthForStream: healthForStream,
    annotateCards: annotateCards,
    startStreamVerification: startStreamVerification,
    availabilityLabel: availabilityLabel,
  };
  global.startStreamVerification = startStreamVerification;
})(window);
