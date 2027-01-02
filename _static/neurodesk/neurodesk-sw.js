// NeurodeskEDU: cross-origin isolation for interactive pages.
//
// The browser Linux kernel shares WebAssembly memory between its CPU
// workers, which needs a cross-origin isolated page. GitHub Pages cannot
// send the headers, so this worker adds them to the interactive pages,
// runtime assets/workers, and sandboxed widget iframes (_static/widgets/)
// so saved widgets keep rendering after cross-origin isolation is active.
// COEP "credentialless" keeps cross-origin images, fonts and scripts
// working without CORP headers.
// The runtime registers it only when a reader starts a kernel.

const scope = new URL(self.registration.scope);
const runtimePrefix = new URL("_static/neurodesk/", scope).pathname;
const widgetsPrefix = new URL("_static/widgets/", scope).pathname;
// Replaced at build time by build_book.py with a JSON array of interactive routes.
const INLINED_ROUTES = ["examples/electrophysiology/eeg-with-mne/", "examples/template/", "examples/workflows/bids-conversion/", "examples/workflows/magic-commands/", "examples/workflows/nipype-full/", "examples/workflows/nipype-short/", "examples/workflows/pybids/", "tutorials/about-neurodesk/accessing-neurodesk-tools/", "tutorials/about-neurodesk/myst-neurodesk/", "tutorials/about-neurodesk/rise-slideshow/", "tutorials/phase-processing/swi/", "tutorials/phase-processing/unwrapping/"];
let interactive;

function routes() {
  if (Array.isArray(INLINED_ROUTES)) {
    return Promise.resolve(new Set(INLINED_ROUTES));
  }
  if (!interactive) {
    const pending = fetch(new URL("_static/neurodesk/pages.json", scope))
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((site) => new Set(Object.keys(site.pages ?? {})));
    interactive = pending;
    pending.catch(() => {
      if (interactive === pending) interactive = undefined;
    });
  }
  return interactive.catch(() => new Set());
}

function route(url) {
  let path;
  try {
    path = decodeURI(url.pathname);
  } catch {
    return undefined;
  }
  if (!path.startsWith(scope.pathname)) return undefined;
  path = path.slice(scope.pathname.length).replace(/index\.html$/, "");
  return path && !path.endsWith("/") ? `${path}/` : path;
}

function hasPrefix(url, prefix) {
  let path;
  try {
    path = decodeURI(url.pathname);
  } catch {
    return false;
  }
  return path.startsWith(prefix);
}

function isolated(response, corp) {
  if (response.type === "opaqueredirect" || response.status === 0) return response;
  const headers = new Headers(response.headers);
  headers.set("Cross-Origin-Opener-Policy", "same-origin");
  headers.set("Cross-Origin-Embedder-Policy", "credentialless");
  if (corp) headers.set("Cross-Origin-Resource-Policy", corp);
  return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
}

async function shouldIsolateEmbedded(event, url) {
  // Always isolate Neurodesk runtime assets/workers and saved widget iframes:
  // browsers send an empty clientId for iframe navigations, and widget iframes
  // must carry COEP credentialless when embedded in an isolated page (harmless otherwise).
  if (hasPrefix(url, runtimePrefix) || hasPrefix(url, widgetsPrefix)) return true;
  if (!event.clientId) return false;
  try {
    const client = await self.clients.get(event.clientId);
    if (!client) return false;
    const clientUrl = new URL(client.url);
    if (clientUrl.origin !== scope.origin) return false;
    if (hasPrefix(clientUrl, runtimePrefix)) return true;
    const pages = await routes();
    const clientRoute = route(clientUrl);
    return clientRoute !== undefined && pages.has(clientRoute);
  } catch {
    return false;
  }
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
    event.respondWith(
      Promise.all([routes(), fetch(request)]).then(([pages, response]) => {
        const page = route(url);
        return page !== undefined && pages.has(page) ? isolated(response) : response;
      })
    );
  } else if (embedded) {
    event.respondWith(
      Promise.all([shouldIsolateEmbedded(event, url), fetch(request)]).then(([isolate, response]) =>
        isolate ? isolated(response, hasPrefix(url, widgetsPrefix) ? "cross-origin" : "same-origin") : response
      )
    );
  }
});
