// Serves dashboard.html at gestaltschaft.com/bubble (a port of serve_dashboard.py), the same page as
// Markdown at /bubble/llms.txt, and nothing else.
import page from "../public/dashboard.html";
import llms from "../public/llms.txt";

const STALE_HOURS = 30; // the page is rebuilt twice a day; older than this means a run or an upload failed

// The page has no scripts, images or forms, so the browser is told to refuse all of them.
const SECURITY_HEADERS = {
  "Content-Security-Policy":
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Cache-Control": "no-cache",
};

// When bubble_watch.py fetched the data (its <meta name='generated'>); NaN if missing.
const GENERATED = Date.parse((page.match(/<meta name='generated' content='([^']+)'>/) || [])[1]);

export default {
  fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/bubble/") {
      return Response.redirect(`${url.origin}/bubble${url.search}`, 301);
    }
    const text = url.pathname === "/bubble/llms.txt";
    if (url.pathname !== "/bubble" && !text) {
      return new Response("Not found", { status: 404, headers: SECURITY_HEADERS });
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed", { status: 405, headers: { ...SECURITY_HEADERS, Allow: "GET, HEAD" } });
    }
    let body = text ? llms : page;
    const age = (Date.now() - GENERATED) / 3.6e6;
    if (!(age <= STALE_HOURS)) { // say so on the page itself, so nobody reads old numbers as today's
      const when = Number.isNaN(age) ? "at an unknown time" : `${Math.round(age)} hours ago`;
      const notice = `This page was last rebuilt ${when}: the update has failed, so these numbers may be out of date.`;
      body = text
        ? body.replace("\n", `\n\n**${notice}**\n`) // under the title, which is the first line
        : body.replace("<body>", `<body><p style="border:2px solid #b00020;padding:8px;font-weight:700">${notice}</p>`);
    }
    return new Response(request.method === "HEAD" ? null : body, {
      headers: { ...SECURITY_HEADERS, "Content-Type": `text/${text ? "plain" : "html"}; charset=utf-8` },
    });
  },
};
