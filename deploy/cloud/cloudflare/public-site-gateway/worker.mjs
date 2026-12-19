// Optional read-only public-site gateway for a private Cloudflare R2 bucket.
//
// Security posture:
//   * Only GET and HEAD are allowed; request bodies are never read.
//   * Served paths must exactly match an entry in the site manifest.
//   * Manifest entries must point under the site's "<prefix>/files/" directory
//     derived from SITE_MANIFEST_KEY, use an allowlisted ASCII path/key, and
//     use an allowlisted content type.
//   * Manifest and response sizes, path lengths, method and config are bounded.
//   * No credentials: the Worker only uses the R2 binding (env.SITE_BUCKET).
//   * No listing, no directory index, no redirects, no outbound network calls.
//   * Errors are static strings; no bucket keys, manifest contents, or raw
//     exception text are returned or logged.

const SCHEMA = "sahayak.cloudflare-public-site.v1";
const DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024;
const HARD_MAX_RESPONSE_BYTES = 50 * 1024 * 1024;
const DEFAULT_MAX_MANIFEST_BYTES = 512 * 1024;
const HARD_MAX_MANIFEST_BYTES = 2 * 1024 * 1024;
const MAX_FILES = 256;
const MAX_PATH_LENGTH = 1024;
const CACHE_CONTROL = "public, max-age=60";
const SEGMENT = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const CHARSET_TYPES = new Set([
  "text/html",
  "text/css",
  "text/javascript",
  "application/json",
  "text/plain",
  "image/svg+xml",
]);
const ALLOWED_TYPES = new Set([
  ...CHARSET_TYPES,
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "image/avif",
  "image/x-icon",
  "font/woff",
  "font/woff2",
  "application/pdf",
]);

function parseLimit(value, fallback, hardMax) {
  if (value === undefined || value === null || value === "") {
    return fallback;
  }
  if (typeof value !== "string" && typeof value !== "number") {
    return null;
  }
  const text = String(value).trim();
  if (!/^[0-9]{1,10}$/.test(text)) {
    return null;
  }
  const parsed = Number(text);
  if (!Number.isSafeInteger(parsed) || parsed < 1 || parsed > hardMax) {
    return null;
  }
  return parsed;
}

function validKey(key) {
  if (typeof key !== "string" || key.length === 0 || key.length > 1024) {
    return false;
  }
  if (key.startsWith("/") || key.endsWith("/") || key.includes("//")) {
    return false;
  }
  if (key.includes("\\")) {
    return false;
  }
  for (const char of key) {
    const code = char.codePointAt(0);
    if (code < 32 || code === 127) {
      return false;
    }
  }
  for (const segment of key.split("/")) {
    if (!SEGMENT.test(segment) || segment.includes("..") || segment.endsWith(".")) {
      return false;
    }
  }
  return true;
}

function validSitePath(path) {
  if (typeof path !== "string" || path.length < 2 || path.length > 513) {
    return false;
  }
  if (!path.startsWith("/") || path.endsWith("/") || path.includes("//")) {
    return false;
  }
  if (path.includes("\\")) {
    return false;
  }
  for (const char of path) {
    const code = char.codePointAt(0);
    if (code < 32 || code === 127) {
      return false;
    }
  }
  for (const segment of path.slice(1).split("/")) {
    if (!SEGMENT.test(segment) || segment.includes("..") || segment.endsWith(".")) {
      return false;
    }
  }
  return true;
}

function textResponse(status, message, isHead, extraHeaders = {}) {
  const headers = {
    "Content-Type": "text/plain; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    ...extraHeaders,
  };
  return new Response(isHead ? null : message, { status, headers });
}

function cancelBody(value) {
  try {
    const body = value && value.body;
    if (body && typeof body.cancel === "function") {
      body.cancel().catch(() => {});
    }
  } catch {
    // Best-effort cleanup only; never surface body/stream details.
  }
}

async function handleFetch(request, env) {
  const method = request && request.method;
  if (method !== "GET" && method !== "HEAD") {
    return textResponse(405, "method not allowed", false, { Allow: "GET, HEAD" });
  }
  const isHead = method === "HEAD";

  if (!env || typeof env !== "object" || !env.SITE_BUCKET || typeof env.SITE_BUCKET.get !== "function") {
    return textResponse(500, "gateway error", isHead);
  }
  const manifestKey = env.SITE_MANIFEST_KEY;
  if (!validKey(manifestKey) || !manifestKey.endsWith("/manifest.json")) {
    return textResponse(500, "gateway error", isHead);
  }
  const maxResponseBytes = parseLimit(
    env.MAX_RESPONSE_BYTES,
    DEFAULT_MAX_RESPONSE_BYTES,
    HARD_MAX_RESPONSE_BYTES,
  );
  const maxManifestBytes = parseLimit(
    env.MAX_MANIFEST_BYTES,
    DEFAULT_MAX_MANIFEST_BYTES,
    HARD_MAX_MANIFEST_BYTES,
  );
  if (maxResponseBytes === null || maxManifestBytes === null) {
    return textResponse(500, "gateway error", isHead);
  }

  const filesPrefix = manifestKey.slice(0, -"manifest.json".length) + "files/";
  let target;
  try {
    const url = new URL(request.url);
    target = url.pathname;
  } catch {
    return textResponse(400, "bad request", isHead);
  }
  if (typeof target !== "string" || target.length > MAX_PATH_LENGTH) {
    return textResponse(404, "not found", isHead);
  }
  if (target === "/") {
    target = "/index.html";
  }

  let manifestObject;
  try {
    manifestObject = await env.SITE_BUCKET.get(manifestKey);
  } catch {
    return textResponse(502, "storage unavailable", isHead);
  }
  if (manifestObject === null || manifestObject === undefined) {
    return textResponse(404, "not found", isHead);
  }
  if (
    typeof manifestObject.size !== "number" ||
    !Number.isFinite(manifestObject.size) ||
    manifestObject.size < 0 ||
    manifestObject.size > maxManifestBytes
  ) {
    cancelBody(manifestObject);
    return textResponse(500, "gateway error", isHead);
  }

  let manifest;
  try {
    const text = await manifestObject.text();
    if (typeof text !== "string") {
      return textResponse(500, "gateway error", isHead);
    }
    manifest = JSON.parse(text);
  } catch {
    return textResponse(500, "gateway error", isHead);
  }
  if (
    !manifest ||
    typeof manifest !== "object" ||
    manifest.schema !== SCHEMA ||
    !Array.isArray(manifest.files) ||
    manifest.files.length > MAX_FILES
  ) {
    return textResponse(500, "gateway error", isHead);
  }

  const seenPaths = new Set();
  let entry = null;
  for (const candidate of manifest.files) {
    if (!candidate || typeof candidate !== "object") {
      return textResponse(500, "gateway error", isHead);
    }
    if (!validSitePath(candidate.path) || seenPaths.has(candidate.path)) {
      return textResponse(500, "gateway error", isHead);
    }
    seenPaths.add(candidate.path);
    if (
      typeof candidate.key !== "string" ||
      !validKey(candidate.key) ||
      !candidate.key.startsWith(filesPrefix)
    ) {
      return textResponse(500, "gateway error", isHead);
    }
    if (typeof candidate.content_type !== "string" || !ALLOWED_TYPES.has(candidate.content_type)) {
      return textResponse(500, "gateway error", isHead);
    }
    if (
      !Number.isSafeInteger(candidate.size) ||
      candidate.size < 0 ||
      candidate.size > maxResponseBytes
    ) {
      return textResponse(500, "gateway error", isHead);
    }
    if (candidate.path === target) {
      entry = candidate;
    }
  }
  if (entry === null) {
    return textResponse(404, "not found", isHead);
  }

  let object;
  try {
    object = await env.SITE_BUCKET.get(entry.key);
  } catch {
    return textResponse(502, "storage unavailable", isHead);
  }
  if (object === null || object === undefined) {
    return textResponse(404, "not found", isHead);
  }
  if (
    typeof object.size !== "number" ||
    !Number.isFinite(object.size) ||
    object.size !== entry.size ||
    object.size > maxResponseBytes
  ) {
    cancelBody(object);
    return textResponse(502, "object unavailable", isHead);
  }

  const headers = {
    "Content-Type": CHARSET_TYPES.has(entry.content_type)
      ? `${entry.content_type}; charset=utf-8`
      : entry.content_type,
    "Content-Length": String(entry.size),
    "Cache-Control": CACHE_CONTROL,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
  };
  if (isHead) {
    cancelBody(object);
    return new Response(null, { status: 200, headers });
  }
  return new Response(object.body, { status: 200, headers });
}

export default {
  async fetch(request, env, _ctx) {
    try {
      return await handleFetch(request, env);
    } catch {
      return textResponse(500, "gateway error", false);
    }
  },
};
