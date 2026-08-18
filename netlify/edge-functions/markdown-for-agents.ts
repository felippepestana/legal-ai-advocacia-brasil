/**
 * markdown-for-agents — serve Markdown instead of HTML to AI agents.
 *
 * When a request carries `Accept: text/markdown`, this edge function fetches the
 * normal HTML response from the origin, strips the page chrome (scripts, styles,
 * nav, header, footer, sidebars) and returns the remaining content converted to
 * Markdown. Typical savings are ~80% of the tokens an agent would spend reading
 * the raw HTML. Every other request is passed straight through untouched.
 *
 * ---------------------------------------------------------------------------
 * TESTING THE DEPLOYED SITE
 * ---------------------------------------------------------------------------
 * Markdown response (what an AI agent gets):
 *
 *   curl -H "Accept: text/markdown" https://your-site.netlify.app/path
 *
 * Normal HTML response (unchanged pass-through — no Accept header):
 *
 *   curl https://your-site.netlify.app/path
 *
 * Show the estimated token count that was returned:
 *
 *   curl -sD - -o /dev/null -H "Accept: text/markdown" \
 *     https://your-site.netlify.app/ | grep -i x-markdown-tokens
 *
 * ---------------------------------------------------------------------------
 * TESTING LOCALLY
 * ---------------------------------------------------------------------------
 * Edge functions are emulated by the Netlify CLI, so no deploy is needed:
 *
 *   netlify dev --port 8889
 *   curl -H "Accept: text/markdown" http://localhost:8889/
 *
 * Local runs ignore HTTP cache headers, so every request re-executes this file.
 * Saving the file is enough to pick up changes.
 *
 * ---------------------------------------------------------------------------
 * ADDING OR REMOVING PATHS
 * ---------------------------------------------------------------------------
 * The routes this function runs on are declared in `netlify.toml`, under the
 * `[[edge_functions]]` block whose `function = "markdown-for-agents"`. Nothing
 * in this file needs to change to alter the scope.
 *
 *   - To ADD a path: widen `path`, or add another entry to it. `path` accepts a
 *     single pattern or a list, e.g. path = ["/docs/*", "/blog/*"].
 *   - To REMOVE a path: add it to `excludedPath`. Exclusions always win over
 *     `path`, which is why asset and API routes are listed there.
 *   - Patterns must start with `/`. `*` is a wildcard that also matches `/`, so
 *     `/*.css` covers `/assets/app.css` as well as `/app.css`.
 *
 * Excluding a path is only a performance optimisation: responses that are not
 * HTML (images, JSON, JavaScript, already-Markdown files) are detected below by
 * their `Content-Type` and returned unmodified regardless of configuration.
 */

import type { Context } from '@netlify/edge-functions'
// Turndown is imported from a pinned URL rather than the Deno-style
// `npm:turndown` specifier: Netlify's edge bundler resolves npm packages out of
// node_modules and fails to bundle `npm:` specifiers. A URL import keeps this
// site free of a root package.json, whose node_modules would otherwise land in
// the publish directory. The module is vendored into the deployed bundle at
// build time, so serving it does not depend on the CDN.
import TurndownService from 'https://esm.sh/turndown@7.2.4'

/** Header value an agent sends to opt into Markdown. */
const MARKDOWN_MEDIA_TYPE = 'text/markdown'

/** Page chrome that carries no article content. */
const CHROME_ELEMENTS = [
  'script',
  'style',
  'noscript',
  'template',
  'svg',
  'canvas',
  'iframe',
  'nav',
  'header',
  'footer',
  'aside',
]

/** Class / id fragments that mark a container as navigation or a sidebar. */
const CHROME_NAMES =
  /(^|[-_\s])(sidebar|side-bar|sidenav|nav|navbar|navigation|menu|breadcrumbs?|toc|masthead|banner|cookie|consent|skip-link|social|share|newsletter|advert|ads?)([-_\s]|$)/i

let turndown: TurndownService | undefined

/**
 * Build (once per isolate) a Turndown instance that drops page chrome. Turndown
 * parses with a real DOM, so element removal here is structural rather than a
 * regex over markup.
 */
function getTurndown(): TurndownService {
  if (turndown) return turndown

  const service = new TurndownService({
    headingStyle: 'atx',
    codeBlockStyle: 'fenced',
    bulletListMarker: '-',
    emDelimiter: '_',
    hr: '---',
  })

  service.remove(CHROME_ELEMENTS as never)

  // Containers that are navigation or sidebars by convention rather than by tag.
  service.remove(((node: Element) => {
    const role = node.getAttribute?.('role')
    if (role && /^(navigation|banner|contentinfo|complementary|search)$/i.test(role)) {
      return true
    }
    if (node.getAttribute?.('aria-hidden') === 'true') return true
    const name = `${node.getAttribute?.('class') ?? ''} ${node.getAttribute?.('id') ?? ''}`
    return name.trim().length > 0 && CHROME_NAMES.test(name)
  }) as never)

  turndown = service
  return service
}

/** Return the inner markup of the first matching element, if the page has one. */
function extractElement(html: string, tag: string): string | undefined {
  const match = new RegExp(`<${tag}\\b[^>]*>([\\s\\S]*?)</${tag}\\s*>`, 'i').exec(html)
  return match?.[1]
}

/**
 * Narrow a full document down to the region that holds its content, preferring
 * the most specific wrapper the page provides.
 */
function isolateContent(html: string): string {
  return (
    extractElement(html, 'main') ??
    extractElement(html, 'article') ??
    extractElement(html, 'body') ??
    html
  )
}

/** First `<title>` of the document, with surrounding whitespace collapsed. */
function extractTitle(html: string): string | undefined {
  const title = extractElement(html, 'title')?.replace(/\s+/g, ' ').trim()
  return title && title.length > 0 ? title : undefined
}

function toMarkdown(html: string): string {
  const markdown = getTurndown()
    .turndown(isolateContent(html))
    // Collapse the runs of blank lines left behind by removed chrome.
    .replace(/\n{3,}/g, '\n\n')
    .trim()

  // Give the document a heading when the content region did not carry one.
  const title = extractTitle(html)
  if (title && !markdown.startsWith('#')) {
    return `# ${title}\n\n${markdown}`.trim()
  }
  return markdown
}

/** Rough token estimate: ~4 characters per token. */
function estimateTokens(text: string): string {
  return String(Math.ceil(text.length / 4))
}

export default async (request: Request, context: Context) => {
  // Pass through anything that is not an agent asking for Markdown.
  if (!request.headers.get('accept')?.toLowerCase().includes(MARKDOWN_MEDIA_TYPE)) {
    return
  }
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return
  }

  // Ask the origin for HTML — it must not perform its own Markdown negotiation
  // against the agent's Accept header, or there would be nothing to convert.
  let response: Response
  try {
    const headers = new Headers(request.headers)
    headers.set('accept', 'text/html,application/xhtml+xml')
    response = await context.next(new Request(request, { headers }))
  } catch (error) {
    // Without an origin response there is nothing to convert or fall back to,
    // so let the request continue down its normal path.
    console.error('markdown-for-agents: could not read the origin response', error)
    return
  }

  // Non-HTML responses (assets, JSON, redirects, errors) are served as-is.
  if (!response.ok || !response.headers.get('content-type')?.includes('text/html')) {
    return response
  }

  try {
    const markdown = toMarkdown(await response.clone().text())
    if (markdown.length === 0) return response

    const markdownHeaders = new Headers({
      'content-type': 'text/markdown; charset=utf-8',
      'x-markdown-tokens': estimateTokens(markdown),
      'content-signal': 'ai-train=yes, search=yes, ai-input=yes',
      // Keep shared caches from serving Markdown to browsers, and vice versa.
      vary: 'Accept',
    })
    const cacheControl = response.headers.get('cache-control')
    if (cacheControl) markdownHeaders.set('cache-control', cacheControl)

    return new Response(markdown, { status: response.status, headers: markdownHeaders })
  } catch (error) {
    // Any conversion failure falls back to the untouched HTML response.
    console.error('markdown-for-agents: falling back to HTML', error)
    return response
  }
}
