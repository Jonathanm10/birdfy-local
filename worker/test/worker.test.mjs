import assert from "node:assert/strict";
import test from "node:test";
import worker from "../src/index.js";

function b64url(bytes) {
  return Buffer.from(bytes).toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

async function makeSignedJwt(privateKey, kid, payload) {
  const header = { alg: "RS256", typ: "JWT", kid };
  const input = `${b64url(JSON.stringify(header))}.${b64url(JSON.stringify(payload))}`;
  const sig = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", privateKey, new TextEncoder().encode(input));
  return `${input}.${b64url(new Uint8Array(sig))}`;
}

function makeFakeBucket(files) {
  return {
    async head(key) {
      const data = files[key];
      if (!data) return null;
      return {
        size: data.length,
        httpEtag: `"etag-${key}"`,
        writeHttpMetadata() {},
      };
    },
    async get(key, opts = {}) {
      const data = files[key];
      if (!data) return null;
      const slice = opts.range ? data.subarray(opts.range.offset, opts.range.offset + opts.range.length) : data;
      return {
        size: data.length,
        httpEtag: `"etag-${key}"`,
        body: slice,
        writeHttpMetadata() {},
      };
    },
  };
}

test("worker enforces Access JWT, allowlists paths, and serves Range requests", async () => {
  const { publicKey, privateKey } = await crypto.subtle.generateKey(
    { name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" },
    true,
    ["sign", "verify"],
  );
  const publicJwk = { ...(await crypto.subtle.exportKey("jwk", publicKey)), kid: "test-kid-1", alg: "RS256", use: "sig" };

  const teamDomain = "https://unit-test.cloudflareaccess.com";
  const aud = "test-aud-tag";
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    assert.equal(String(url), `${teamDomain}/cdn-cgi/access/certs`);
    return new Response(JSON.stringify({ keys: [publicJwk] }), { status: 200 });
  };

  try {
    const env = {
      ACCESS_TEAM_DOMAIN: teamDomain,
      ACCESS_AUD: aud,
      BIRDFY_BUCKET: makeFakeBucket({
        "index.html": Buffer.from("<h1>Carnet</h1>"),
        "media/2026-12-16/clip.mp4": Buffer.from("0123456789abcdef"),
        "birdfy.db": Buffer.from("secret-db"),
      }),
    };

    const unauth = await worker.fetch(new Request("https://birds.example.com/"), env);
    assert.equal(unauth.status, 401);

    const wrongAudJwt = await makeSignedJwt(privateKey, "test-kid-1", {
      iss: teamDomain,
      aud: ["other-aud"],
      exp: Math.floor(Date.now() / 1000) + 300,
    });
    const forbidden = await worker.fetch(
      new Request("https://birds.example.com/", { headers: { "Cf-Access-Jwt-Assertion": wrongAudJwt } }),
      env,
    );
    assert.equal(forbidden.status, 403);

    const validJwt = await makeSignedJwt(privateKey, "test-kid-1", {
      iss: teamDomain,
      aud: [aud],
      exp: Math.floor(Date.now() / 1000) + 300,
    });
    const authHeaders = { "Cf-Access-Jwt-Assertion": validJwt };

    const indexResp = await worker.fetch(new Request("https://birds.example.com/", { headers: authHeaders }), env);
    assert.equal(indexResp.status, 200);
    assert.equal(await indexResp.text(), "<h1>Carnet</h1>");
    assert.equal(indexResp.headers.get("X-Robots-Tag"), "noindex, nofollow, noarchive");
    assert.equal(indexResp.headers.get("Cache-Control"), "private, no-cache");

    const blockedDb = await worker.fetch(new Request("https://birds.example.com/birdfy.db", { headers: authHeaders }), env);
    assert.equal(blockedDb.status, 404);

    const blockedTraversal = await worker.fetch(
      new Request("https://birds.example.com/media/2026-12-16/../../birdfy.db", { headers: authHeaders }),
      env,
    );
    assert.equal(blockedTraversal.status, 404);

    const rangeResp = await worker.fetch(
      new Request("https://birds.example.com/media/2026-12-16/clip.mp4", {
        headers: { ...authHeaders, Range: "bytes=2-5" },
      }),
      env,
    );
    assert.equal(rangeResp.status, 206);
    assert.equal(rangeResp.headers.get("Content-Range"), "bytes 2-5/16");
    assert.equal(rangeResp.headers.get("Content-Length"), "4");
    assert.equal(await rangeResp.text(), "2345");

    const badRangeResp = await worker.fetch(
      new Request("https://birds.example.com/media/2026-12-16/clip.mp4", {
        headers: { ...authHeaders, Range: "bytes=100-200" },
      }),
      env,
    );
    assert.equal(badRangeResp.status, 416);
    assert.equal(badRangeResp.headers.get("Content-Range"), "bytes */16");

    const postResp = await worker.fetch(
      new Request("https://birds.example.com/", { method: "POST", headers: authHeaders }),
      env,
    );
    assert.equal(postResp.status, 405);
  } finally {
    globalThis.fetch = origFetch;
  }
});
