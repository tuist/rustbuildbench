const CANONICAL_HOST = "rustbuildbench.com";

// The Markdown twin of a page: / -> /index.md, /tools/x/ -> /tools/x.md.
export function markdownPath(pathname) {
  if (pathname.endsWith(".md")) return pathname;
  if (pathname === "/" || pathname === "") return "/index.md";
  return `${pathname.replace(/\/(index\.html)?$/, "")}.md`;
}

const wantsMarkdown = (request) => (request.headers.get("Accept") ?? "").includes("text/markdown");

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.hostname !== CANONICAL_HOST || url.protocol !== "https:") {
      url.hostname = CANONICAL_HOST;
      url.protocol = "https:";
      url.port = "";
      return Response.redirect(url.toString(), 301);
    }
    const markdown = wantsMarkdown(request) || url.pathname.endsWith(".md");
    if (markdown) {
      url.pathname = markdownPath(url.pathname);
      const asset = await env.ASSETS.fetch(new Request(url, request));
      if (asset.ok) {
        const response = new Response(asset.body, asset);
        response.headers.set("Content-Type", "text/markdown; charset=utf-8");
        response.headers.set("Vary", "Accept");
        return response;
      }
      if (url.pathname !== new URL(request.url).pathname) return env.ASSETS.fetch(request);
      return asset;
    }
    const response = await env.ASSETS.fetch(request);
    if (!response.headers.has("Vary")) {
      const varied = new Response(response.body, response);
      varied.headers.set("Vary", "Accept");
      return varied;
    }
    return response;
  },
};
