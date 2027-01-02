// Resizes sandboxed widget iframes via validated postMessage events instead of same-origin frameElement access.
(() => {
  const MIN_HEIGHT = 80;
  const MAX_HEIGHT = 4000;

  window.addEventListener("message", (event) => {
    const data = event.data;
    if (!data || data.type !== "nd-widget-height") return;
    if (typeof data.height !== "number" || !Number.isFinite(data.height)) return;
    const height = Math.round(Math.min(MAX_HEIGHT, Math.max(MIN_HEIGHT, data.height)));
    for (const frame of document.querySelectorAll('iframe[data-nd-widget]')) {
      if (frame.contentWindow === event.source) {
        frame.style.height = height + "px";
        break;
      }
    }
  });
})();
