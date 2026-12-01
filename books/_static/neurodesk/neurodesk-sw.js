// NeurodeskEDU: cross-origin isolation for interactive pages.
//
// The browser Linux kernel shares WebAssembly memory between its CPU
// workers, which needs a cross-origin isolated page. GitHub Pages cannot
// send the headers, so this worker adds them to the interactive pages (and
// the frames and workers they open). COEP "credentialless" keeps
// cross-origin images, fonts and scripts working without CORP headers.
// The runtime registers it only when a reader starts a kernel.

const scope = new URL(self.registration.scope);
let interactive;

function routes() {
  interactive ??= fetch(new URL("_static/neurodesk/pages.json", scope))
    .then((response) => (response.ok ? response.json() : { pages: {} }))
    .then((site) => new Set(Object.keys(site.pages ?? {})))
    .catch(() => new Set());
  return interactive;
}

function route(url) {
  let path = decodeURI(url.pathname);
  if (!path.startsWith(scope.pathname)) return undefined;
  path = path.slice(scope.pathname.length).replace(/index\.html$/, "");
  return path && !path.endsWith("/") ? `${path}/` : path;
}

function isolated(response) {
  if (response.type === "opaqueredirect" || response.status === 0) return response;
  const headers = new Headers(response.headers);
  headers.set("Cross-Origin-Opener-Policy", "same-origin");
  headers.set("Cross-Origin-Embedder-Policy", "credentialless");
  return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
}

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== scope.origin) return;
  if (request.cache === "only-if-cached" && request.mode !== "same-origin") return;
  const embedded = request.destination === "iframe" || request.destination === "worker" || request.destination === "sharedworker";
  if (request.mode === "navigate" && !embedded) {
    event.respondWith(routes().then((pages) => {
      const page = route(url);
      return fetch(request).then((response) => (page !== undefined && pages.has(page) ? isolated(response) : response));
    }));
  } else if (embedded) {
    event.respondWith(fetch(request).then(isolated));
  }
});
