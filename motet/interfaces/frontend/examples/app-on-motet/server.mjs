/**
 * Motet sample app - the app's own backend
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * The part of an app that knows who is signed in. A real app has its own
 * sign-in (a session cookie, Auth0, Clerk, Cognito) and, if that sign-in
 * issues tokens Motet can verify, needs no code like this at all: the page
 * sends the token it already holds. This sample has no sign-in, so it takes
 * the name the page sends and signs a ten-minute token for it with the key
 * from `npm run keys`. Motet verifies the token with the public half, which
 * the organization's admin added as an identity provider.
 *
 * POST /session {"user": "ada"}  ->  {"token": "...", "expires_at": 1767225600}
 *
 * Usage: npm run server        (port 5198; the page reaches it through Vite's proxy)
 */
import { createPrivateKey, sign } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";

const ISSUER = process.env.SAMPLE_ISSUER || "https://sample-app.example";
const AUDIENCE = process.env.SAMPLE_AUDIENCE || "sample-app";
const TOKEN_SECONDS = 600;

const key = createPrivateKey(readFileSync(new URL(".keys/private.pem", import.meta.url)));
const part = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");

/** A token for one of the app's users: who they are (`sub`), who signed it (`iss`), who it is for (`aud`). */
function tokenFor(user) {
  const now = Math.floor(Date.now() / 1000);
  const claims = { iss: ISSUER, aud: AUDIENCE, sub: user, name: user, iat: now, exp: now + TOKEN_SECONDS };
  const signed = `${part({ alg: "EdDSA", typ: "JWT", kid: "sample-1" })}.${part(claims)}`;
  return { token: `${signed}.${sign(null, Buffer.from(signed), key).toString("base64url")}`, expires_at: claims.exp };
}

createServer((request, response) => {
  if (request.method !== "POST" || request.url !== "/session") {
    response.writeHead(404).end();
    return;
  }
  let body = "";
  request.on("data", (chunk) => { body += chunk; });
  request.on("end", () => {
    let user = "";
    try {
      user = String(JSON.parse(body || "{}").user || "");
    } catch {
      // Not JSON: refused below with the empty name.
    }
    // A subject is 1 to 128 characters of letters, digits and ._@+|=:~-
    if (!/^[A-Za-z0-9._@+|=:~-]{1,128}$/.test(user)) {
      response.writeHead(400, { "Content-Type": "application/json" }).end(JSON.stringify({ error: "name not usable" }));
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(tokenFor(user)));
  });
}).listen(5198, "127.0.0.1", () => console.log("The sample's backend is on http://127.0.0.1:5198"));
