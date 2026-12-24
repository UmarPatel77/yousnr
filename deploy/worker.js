// Runs at Cloudflare, in front of yousnr.com (route yousnr.com/*). README: "At Cloudflare's edge".
//
// GitHub Pages has a page for every video that's been published, and those go straight through. For a video it
// doesn't have yet, all it can send is "404" with a waiting screen whose script fetches the transcript. A browser
// runs that. AI tools, link previews and anything else that only reads the link can't, and gave up at the 404.
// So for those, this gets the finished page from the YouSNR server.
//
// The server decides who gets what (/api/open in yousnr.py), so this file should rarely need to change.

const SERVER = 'https://api.yousnr.com';

export default {
  async fetch(request, env, ctx) {
    ctx.passThroughOnException();              // if this ever breaks, the site works as if it weren't here
    const page = await fetch(request);
    if (page.status !== 404 || !['GET', 'HEAD'].includes(request.method)) return page;
    const url = new URL(request.url), id = videoId(url);
    if (!id) return page;
    if (url.pathname !== `/${id}/`) {          // /shorts/ID, /embed/ID, a pasted YouTube link...
      const t = /^(\d+)s?$/.exec(url.searchParams.get('t') || '');
      return new Response(null, {status: 302, headers: {location: `${url.origin}/${id}/` + (t ? `#t=${t[1]}` : '')}});
    }

    // A person opening the page: straight to it if the server has it already (it's published a few minutes later).
    // Otherwise the waiting screen, which works but isn't "not found".
    if (request.headers.get('sec-fetch-mode') === 'navigate') {
      const made = await ask(`/api/page/${id}?poll=1&wait=0`, request, 4000);
      if (made && made.status === 200) return finish(made, request);
      return made && made.status === 404 ? page : new Response(page.body, {status: 200, headers: fresh(page.headers)});
    }

    // Anything else: the page itself, or in plain words why there isn't one.
    const made = await ask(`/api/open/${id}`, request);
    if (made) return /^text\/html/.test(made.headers.get('content-type')) ? finish(made, request) : page;
    return new Response(OFFLINE, {status: 503, headers: {'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store', 'retry-after': '600'}});
  },
};

// The video in any of the addresses people get by swapping the domain. Stricter than 404.html's version, because
// this one also hears from everyone who's probing the site for /wp-admin.
function videoId(url) {
  let path = url.pathname;
  try { path = decodeURIComponent(path); } catch { return null; }
  const v = url.searchParams.get('v');
  if (/\/watch\/?$/.test(path)) return /^[\w-]{11}$/.test(v || '') ? v : null;
  const m = path.match(/^\/(?:(?:https?:\/\/?)?(?:www\.|m\.|music\.)?(?:youtube(?:-nocookie)?\.com|youtu\.be)\/)?(?:(?:shorts|embed|live|v|e)\/)?([\w-]{11})\/?$/);
  return m && m[1];
}

// The server's answer, or null if it's off. Its own answers are pages (or JSON for the waiting screen); when it's
// off, Cloudflare answers for it with a 5xx.
async function ask(path, request, ms) {
  const headers = new Headers(request.headers);
  for (const h of ['host', 'cookie', 'range', 'if-none-match', 'if-modified-since']) headers.delete(h);
  try {
    const r = await fetch(SERVER + path, {headers, ...(ms ? {signal: AbortSignal.timeout(ms)} : {})});
    if (r.status < 500 || r.status === 503 && r.headers.has('retry-after')) return r;
    await r.body?.cancel();
  } catch {}
  return null;
}

function finish(r, request) {
  if (request.method !== 'HEAD') return r;
  r.body?.cancel();
  return new Response(null, r);
}

function fresh(h) {                            // the same address is the finished page soon: don't keep this one
  const headers = new Headers(h);
  for (const k of ['etag', 'last-modified', 'expires', 'age']) headers.delete(k);
  headers.set('cache-control', 'no-store');
  return headers;
}

const OFFLINE = `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>The transcript server is offline — YouSNR</title><meta name="robots" content="noindex"></head>
<body><h1>The transcript server is offline</h1>
<p>New videos can’t be fetched right now. Videos already on YouSNR still work: <a href="https://yousnr.com/recent/">yousnr.com/recent</a>. Try again later.</p>
</body></html>
`;
