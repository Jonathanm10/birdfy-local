const JWKS_CACHE_TTL_SECONDS = 300;
const JWKS_TTL_MS = JWKS_CACHE_TTL_SECONDS * 1000;
const JWT_CLOCK_SKEW_SECONDS = 60;
const ALLOWED_PATH_RE = /^(?:index\.html|thumbs\/[A-Za-z0-9._'-]+\.(?:jpg|jpeg|png|webp)|media\/\d{4}-\d{2}-\d{2}\/[A-Za-z0-9._'-]+\.(?:jpg|jpeg|png|webp|mp4))$/;

let jwksCache = { url: "", expiresAt: 0, keys: new Map() };

function base64UrlToUint8Array(input) {
  const normalized = input.replace(/-/g, "+").replace(/_/g, "/");
  const pad = normalized.length % 4 === 0 ? "" : "=".repeat(4 - (normalized.length % 4));
  const binary = atob(normalized + pad);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function decodeJsonSegment(segment) {
  const bytes = base64UrlToUint8Array(segment);
  return JSON.parse(new TextDecoder().decode(bytes));
}

async function fetchJwks(teamDomain, nowMs, forceRefresh = false) {
  const certsUrl = `${teamDomain.replace(/\/+$/, "")}/cdn-cgi/access/certs`;
  if (!forceRefresh && jwksCache.url === certsUrl && nowMs < jwksCache.expiresAt && jwksCache.keys.size > 0) {
    return jwksCache.keys;
  }

  const resp = await fetch(certsUrl, { cf: { cacheTtl: JWKS_CACHE_TTL_SECONDS, cacheEverything: false } });
  if (!resp.ok) {
    throw new Error(`JWKS fetch failed (${resp.status})`);
  }
  const body = await resp.json();
  const keys = new Map();
  for (const jwk of body.keys || []) {
    if (jwk.kty === "RSA" && jwk.kid) {
      const cryptoKey = await crypto.subtle.importKey(
        "jwk",
        jwk,
        { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
        false,
        ["verify"],
      );
      keys.set(jwk.kid, cryptoKey);
    }
  }
  jwksCache = { url: certsUrl, expiresAt: nowMs + JWKS_TTL_MS, keys };
  return keys;
}

async function verifyAccessJwt(token, teamDomain, expectedAud, nowMs) {
  const parts = token.split(".");
  if (parts.length !== 3) {
    throw new Error("Malformed JWT");
  }
  const [headerB64, payloadB64, sigB64] = parts;
  const header = decodeJsonSegment(headerB64);
  const payload = decodeJsonSegment(payloadB64);

  if (header.alg !== "RS256" || !header.kid) {
    throw new Error("Unsupported JWT algorithm");
  }

  const issuer = teamDomain.replace(/\/+$/, "");
  if (payload.iss !== issuer) {
    throw new Error("JWT issuer mismatch");
  }

  const audList = Array.isArray(payload.aud) ? payload.aud : [payload.aud];
  if (!audList.includes(expectedAud)) {
    throw new Error("JWT audience mismatch");
  }

  const nowSec = Math.floor(nowMs / 1000);
  if (typeof payload.exp !== "number" || payload.exp <= nowSec) {
    throw new Error("JWT expired");
  }
  if (typeof payload.nbf === "number" && payload.nbf > nowSec + JWT_CLOCK_SKEW_SECONDS) {
    throw new Error("JWT not yet valid");
  }

  let keys = await fetchJwks(issuer, nowMs, false);
  let key = keys.get(header.kid);
  if (!key) {
    keys = await fetchJwks(issuer, nowMs, true);
    key = keys.get(header.kid);
  }
  if (!key) {
    throw new Error("Unknown signing key");
  }

  const signingInput = new TextEncoder().encode(`${headerB64}.${payloadB64}`);
  const signature = base64UrlToUint8Array(sigB64);
  const valid = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, signature, signingInput);
  if (!valid) {
    throw new Error("Invalid JWT signature");
  }
  return payload;
}

function resolveObjectKey(pathname) {
  let decoded;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  if (decoded.includes("\\") || decoded.includes("\0") || decoded.includes("..")) {
    return null;
  }
  const key = decoded === "/" || decoded === "" ? "index.html" : decoded.replace(/^\/+/, "");
  if (!ALLOWED_PATH_RE.test(key)) {
    return null;
  }
  return key;
}

function contentTypeForKey(key) {
  if (key.endsWith(".html")) return "text/html; charset=utf-8";
  if (key.endsWith(".mp4")) return "video/mp4";
  if (key.endsWith(".jpg") || key.endsWith(".jpeg")) return "image/jpeg";
  if (key.endsWith(".png")) return "image/png";
  if (key.endsWith(".webp")) return "image/webp";
  return "application/octet-stream";
}

function parseSingleByteRange(rangeHeader, totalSize) {
  const match = /^bytes=(\d*)-(\d*)$/.exec(rangeHeader.trim());
  if (!match) return null;
  const [, startStr, endStr] = match;
  if (startStr === "" && endStr === "") return null;

  let start;
  let end;
  if (startStr === "") {
    const suffix = Number.parseInt(endStr, 10);
    if (!Number.isFinite(suffix) || suffix <= 0) return null;
    start = Math.max(0, totalSize - suffix);
    end = totalSize - 1;
  } else {
    start = Number.parseInt(startStr, 10);
    end = endStr === "" ? totalSize - 1 : Math.min(Number.parseInt(endStr, 10), totalSize - 1);
  }

  if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || start >= totalSize || end < start) {
    return null;
  }
  return { start, end, length: end - start + 1 };
}

function applySecurityHeaders(headers, key) {
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("X-Frame-Options", "DENY");
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("X-Robots-Tag", "noindex, nofollow, noarchive");
  headers.set("Strict-Transport-Security", "max-age=31536000; includeSubDomains");
  headers.set("Accept-Ranges", "bytes");
  if (key === "index.html") {
    headers.set("Cache-Control", "private, no-cache");
  } else {
    headers.set("Cache-Control", "private, max-age=86400");
  }
}

export function createWorker({ now = () => Date.now() } = {}) {
  return {
    async fetch(request, env) {
      if (request.method !== "GET" && request.method !== "HEAD") {
        return new Response("Method Not Allowed", {
          status: 405,
          headers: { Allow: "GET, HEAD" },
        });
      }

      if (!env.ACCESS_TEAM_DOMAIN || !env.ACCESS_AUD || !env.BIRDFY_BUCKET) {
        return new Response("Worker misconfigured", { status: 500 });
      }

      const jwt = request.headers.get("Cf-Access-Jwt-Assertion");
      if (!jwt) {
        return new Response("Unauthorized", { status: 401 });
      }

      try {
        await verifyAccessJwt(jwt, env.ACCESS_TEAM_DOMAIN, env.ACCESS_AUD, now());
      } catch {
        return new Response("Forbidden", { status: 403 });
      }

      const url = new URL(request.url);
      const key = resolveObjectKey(url.pathname);
      if (!key) {
        return new Response("Not Found", { status: 404 });
      }

      const headObj = await env.BIRDFY_BUCKET.head(key);
      if (!headObj) {
        return new Response("Not Found", { status: 404 });
      }

      const headers = new Headers();
      headObj.writeHttpMetadata(headers);
      if (!headers.has("Content-Type")) {
        headers.set("Content-Type", contentTypeForKey(key));
      }
      headers.set("ETag", headObj.httpEtag);
      applySecurityHeaders(headers, key);

      const ifNoneMatch = request.headers.get("If-None-Match");
      if (ifNoneMatch && ifNoneMatch === headObj.httpEtag) {
        return new Response(null, { status: 304, headers });
      }

      if (request.method === "HEAD") {
        headers.set("Content-Length", String(headObj.size));
        return new Response(null, { status: 200, headers });
      }

      const rangeHeader = request.headers.get("Range");
      if (rangeHeader) {
        const parsed = parseSingleByteRange(rangeHeader, headObj.size);
        if (!parsed) {
          headers.set("Content-Range", `bytes */${headObj.size}`);
          return new Response("Range Not Satisfiable", { status: 416, headers });
        }
        const rangedObj = await env.BIRDFY_BUCKET.get(key, {
          range: { offset: parsed.start, length: parsed.length },
        });
        if (!rangedObj) {
          return new Response("Not Found", { status: 404 });
        }
        headers.set("Content-Range", `bytes ${parsed.start}-${parsed.end}/${headObj.size}`);
        headers.set("Content-Length", String(parsed.length));
        return new Response(rangedObj.body, { status: 206, headers });
      }

      const fullObj = await env.BIRDFY_BUCKET.get(key);
      if (!fullObj) {
        return new Response("Not Found", { status: 404 });
      }
      headers.set("Content-Length", String(fullObj.size));
      return new Response(fullObj.body, { status: 200, headers });
    },
  };
}

export default createWorker();
