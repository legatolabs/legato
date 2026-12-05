// Builds legato.computer into site/dist: the landing page as is, and every Markdown doc in the repository rendered
// to a clean-URL page (/docs, /docs/benchmarks, /docs/compare/agent-s3, ...), with the raw Markdown next to each page
// (/docs/benchmarks.md), llms.txt, llms-full.txt, a sitemap and robots.txt. The docs are the same files GitHub shows,
// so the site and the repository cannot drift.  Run: cd site && npm ci && node build.mjs
import { createHash } from "node:crypto";
import { cpSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { dirname, join, posix, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { Marked } from "marked";

const SITE = dirname(fileURLToPath(import.meta.url));
const ROOT = join(SITE, "..");
const DIST = join(SITE, "dist");
const ORIGIN = "https://legato.computer";
const REPO = "https://github.com/legatolabs/legato";
const TODAY = new Date().toISOString().slice(0, 10);   // sitemap lastmod: the day of the build

// sidebar order; anything else under docs/ is still built and linked from the sitemap
const NAV = [
  ["Start", [["README.md", "Overview"], ["docs/setup.md", "Set up"]]],
  ["Ways in", [["docs/mac.md", "Mac app"], ["docs/mcp.md", "Coding agents (MCP)"], ["docs/python.md", "Terminal and Python"]]],
  ["Reference", [["docs/sandboxes.md", "Desktops"], ["docs/models.md", "Models"], 
                 ["docs/benchmarks.md", "Benchmarks"], ["docs/legato-vs-devin.md", "Legato vs Devin"], ["docs/faq.md", "FAQ"]]],
  ["More", [["docs/guides.md", "Guides"], ["docs/compare.md", "Comparisons"]]],
];

// a page under docs/guides/ (or compare/, migrate/) lights up its index in the sidebar
const inSection = (rel, r) => (r === "docs/guides.md" && rel.startsWith("docs/guides/"))
  || (r === "docs/compare.md" && (rel.startsWith("docs/compare/") || rel.startsWith("docs/migrate/")));

function walk(dir) {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n);
    return statSync(p).isDirectory() ? walk(p) : p.endsWith(".md") ? [p] : [];
  });
}

// repository path (posix) -> site URL path
const urlOf = (rel) => (rel === "README.md" ? "/docs" : "/" + rel.replace(/\.md$/, ""));
const esc = (s) => s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
// GitHub's heading anchors: lowercase, apostrophes dropped, other punctuation and spaces to single hyphens
const slug = (s) => s.toLowerCase().replace(/<[^>]+>/g, "").replace(/&#39;|&apos;|['\u2019]/g, "")
  .replace(/&[a-z0-9#]+;/g, " ").replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");

function rewriteHref(href, fromRel) {
  if (/^([a-z]+:|#|\/)/i.test(href)) return href;                 // absolute, mailto, anchor, site path
  const [path, hash] = href.split("#");
  const target = posix.normalize(posix.join(posix.dirname(fromRel), path));
  if (target.endsWith(".md") && (target === "README.md" || target.startsWith("docs/"))) {
    return urlOf(target) + (hash ? "#" + hash : "");
  }
  const kind = existsSync(join(ROOT, target)) && statSync(join(ROOT, target)).isDirectory() ? "tree" : "blob";
  return `${REPO}/${kind}/main/${target}${hash ? "#" + hash : ""}`; // examples/, benchmarks/, LICENSE ... on GitHub
}

function render(md, fromRel) {
  const renderer = {
    heading({ tokens, depth }) {
      const inner = this.parser.parseInline(tokens);
      return `<h${depth} id="${slug(inner)}">${inner}</h${depth}>\n`;
    },
    link({ href, title, tokens }) {
      const h = rewriteHref(href, fromRel);
      const ext = /^https?:/.test(h) && !h.startsWith(ORIGIN) ? ' rel="noopener"' : "";
      return `<a href="${esc(h)}"${title ? ` title="${esc(title)}"` : ""}${ext}>${this.parser.parseInline(tokens)}</a>`;
    },
  };
  const m = new Marked({ gfm: true });
  m.use({ renderer });
  return m.parse(md);
}

function describe(md) {
  const para = md.split(/\n\s*\n/).map((b) => b.trim()).find((b) => b && !/^(#|```|\||-|>|\d+\.)/.test(b)) || "";
  const text = para.replace(/\[([^\]]+)\]\([^)]+\)/g, "$1").replace(/[*_`]/g, "").replace(/\s+/g, " ");
  return text.length > 158 ? text.slice(0, 155).replace(/\s+\S*$/, "") + "..." : text;
}

function page({ title, description, body, rel, url, ld = "" }) {
  const side = NAV.map(([group, items]) => `<div class="g">${group}</div>` + items.map(([r, label]) =>
    `<a href="${urlOf(r)}"${r === rel || inSection(rel, r) ? ' aria-current="page"' : ""}>${label}</a>`).join("")).join("");
  return `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>${esc(title)} · Legato</title>
<meta name="description" content="${esc(description)}">
<link rel="canonical" href="${ORIGIN}${url}">
<link rel="alternate" type="text/markdown" href="${url === "/docs" ? "/docs/index.md" : url + ".md"}">
<link rel="ai-catalog" href="/.well-known/ai-catalog.json">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/brand/favicon-32.png" sizes="32x32" type="image/png">
<link rel="apple-touch-icon" href="/brand/apple-touch-icon.png">
<meta name="theme-color" content="#0a0a0a">
<meta property="og:title" content="${esc(title)} · Legato">
<meta property="og:description" content="${esc(description)}">
<meta property="og:image" content="${ORIGIN}/brand/og.png">
<meta name="twitter:card" content="summary_large_image">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Geist:wght@400;500;600&family=Geist+Mono:wght@400;500&family=Instrument+Serif:ital@0;1&display=swap">
<link rel="stylesheet" href="/styles.css">
${ld}</head>
<body>
${HEADER}
<main class="docs wrap">
  <nav class="side" aria-label="Docs">${side}</nav>
  <article class="doc">
${body}
${rel === "docs/legato-vs-devin.md" ? "" : `    <p class="edit"><a href="${REPO}/blob/main/${rel}" rel="noopener">Edit this page on GitHub</a> · <a href="${url === "/docs" ? "/docs/index.md" : url + ".md"}">Markdown</a></p>
`}  </article>
</main>
${FOOTER}
<script defer src="/_vercel/insights/script.js"></script>
</body>
</html>
`;
}


// schema.org FAQPage from "**Question?**\nAnswer" pairs, for search engines and AI answer engines
function faqLd(md) {
  const items = [];
  for (const block of md.split(/\n\s*\n/)) {
    const m = block.match(/^\*\*(.+\?)\*\*\s*\n([\s\S]+)$/);
    if (m) items.push({ "@type": "Question", name: m[1].trim(),
      acceptedAnswer: { "@type": "Answer", text: m[2].replace(/\[([^\]]+)\]\([^)]+\)/g, "$1").replace(/\s+/g, " ").trim() } });
  }
  if (!items.length) return "";
  return `<script type="application/ld+json">${JSON.stringify({ "@context": "https://schema.org", "@type": "FAQPage", mainEntity: items })}</script>\n`;
}

const shell = readFileSync(join(SITE, "index.html"), "utf8");
const HEADER = shell.match(/<header class="top">[\s\S]*?<\/header>/)[0];
const FOOTER = shell.match(/<footer>[\s\S]*?<\/footer>/)[0];

rmSync(DIST, { recursive: true, force: true });
mkdirSync(DIST, { recursive: true });
for (const f of ["index.html", "mac.html", "styles.css", "site.js", "demo.js", "favicon.svg", "install.sh", "install.ps1"]) cpSync(join(SITE, f), join(DIST, f));
// IndexNow key (Bing and others): https://www.indexnow.org/documentation
for (const f of readdirSync(SITE).filter((n) => /^[0-9a-f]{32}\.txt$/.test(n))) cpSync(join(SITE, f), join(DIST, f));
cpSync(join(SITE, "brand"), join(DIST, "brand"), { recursive: true });
mkdirSync(join(DIST, "media"), { recursive: true });
if (existsSync(join(SITE, "media"))) cpSync(join(SITE, "media"), join(DIST, "media"), { recursive: true });

const files = ["README.md", ...walk(join(ROOT, "docs")).map((p) => relative(ROOT, p).split("\\").join("/"))];
const urls = ["/", "/mac"], full = [];
for (const rel of files) {
  const md = readFileSync(join(ROOT, rel), "utf8");
  const url = urlOf(rel);
  const title = (md.match(/^#\s+(.+)$/m) || [, "Legato"])[1].replace(/[*`]/g, "");
  const out = url === "/docs" ? join(DIST, "docs/index") : join(DIST, url);
  mkdirSync(dirname(out), { recursive: true });
  const ld = rel === "docs/faq.md" ? faqLd(md) : "";
  writeFileSync(out + ".html", page({ title, description: describe(md), body: render(md, rel), rel, url, ld }));
  writeFileSync(out + ".md", md);
  urls.push(url);
  full.push(`<!-- ${ORIGIN}${url} -->\n${md}`);
}
cpSync(join(ROOT, "llms.txt"), join(DIST, "llms.txt"));
writeFileSync(join(DIST, "llms-full.txt"), full.join("\n\n"));
writeFileSync(join(DIST, "sitemap.xml"), `<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n`
  + urls.map((u) => `  <url><loc>${ORIGIN}${u}</loc><lastmod>${TODAY}</lastmod></url>`).join("\n") + "\n</urlset>\n");
// robots.txt: allow everyone, say how the content may be used (Content Signals), and point at the agent catalog
writeFileSync(join(DIST, "robots.txt"), `User-agent: *\nContent-Signal: search=yes, ai-input=yes, ai-train=yes\nAllow: /\n\n`
  + `Sitemap: ${ORIGIN}/sitemap.xml\nAgentmap: ${ORIGIN}/.well-known/ai-catalog.json\n`);

// agent skills (Agent Skills Discovery RFC 0.2.0) from skills/<name>/SKILL.md, and the ARD catalog that lists them
const WK = join(DIST, ".well-known");
const skills = existsSync(join(ROOT, "skills")) ? readdirSync(join(ROOT, "skills")) : [];
const skillEntries = skills.map((name) => {
  const md = readFileSync(join(ROOT, "skills", name, "SKILL.md"));
  mkdirSync(join(WK, "agent-skills", name), { recursive: true });
  writeFileSync(join(WK, "agent-skills", name, "SKILL.md"), md);
  const description = (md.toString().match(/^description:\s*(.+)$/m) || [, ""])[1].trim();
  return { name, type: "skill-md", description, url: `${ORIGIN}/.well-known/agent-skills/${name}/SKILL.md`,
           digest: "sha256:" + createHash("sha256").update(md).digest("hex") };
});
mkdirSync(join(WK, "agent-skills"), { recursive: true });
writeFileSync(join(WK, "agent-skills", "index.json"), JSON.stringify(
  { $schema: "https://schemas.agentskills.io/discovery/0.2.0/schema.json", skills: skillEntries }, null, 2));
writeFileSync(join(WK, "ai-catalog.json"), JSON.stringify({
  specVersion: "1.0",
  host: { displayName: "Legato", identifier: "did:web:legato.computer" },
  entries: [
    ...skillEntries.map((s) => ({ identifier: `urn:air:legato.computer:skill:${s.name}`, displayName: "Use Legato",
      type: "text/markdown", url: s.url, description: s.description,
      representativeQueries: ["run a computer-use agent on a desktop with an open model",
        "open-source alternative to Claude computer use", "drive an E2B desktop with Qwen",
        "computer-use harness for OpenRouter models"] })),
    { identifier: "urn:air:legato.computer:docs:llms-txt", displayName: "Legato documentation index", type: "text/plain",
      url: `${ORIGIN}/llms.txt`, representativeQueries: ["how to install and use legato",
        "legato computer-use benchmarks", "legato mcp server setup"] },
  ],
}, null, 2));
console.log(`built ${files.length} docs pages into ${relative(ROOT, DIST)}`);

// Cache-busting: pages ask for /styles.css?v=<hash> (and the scripts likewise), so a browser holding an older
// stylesheet (it may keep one for up to a day, see vercel.json) never pairs new HTML with old CSS.
{
  const { createHash } = await import("node:crypto");
  const v = (f) => createHash("sha256").update(readFileSync(join(DIST, f))).digest("hex").slice(0, 10);
  const assets = Object.fromEntries(["styles.css", "site.js", "demo.js"].map((f) => [f, v(f)]));
  const walk = (dir) => readdirSync(dir).flatMap((n) => {
    const p = join(dir, n);
    return statSync(p).isDirectory() ? walk(p) : p.endsWith(".html") ? [p] : [];
  });
  for (const p of walk(DIST)) {
    let html = readFileSync(p, "utf8");
    for (const [f, h] of Object.entries(assets)) html = html.replaceAll(`"/${f}"`, `"/${f}?v=${h}"`);
    writeFileSync(p, html);
  }
}
