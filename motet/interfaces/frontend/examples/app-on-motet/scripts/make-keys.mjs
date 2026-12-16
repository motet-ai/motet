/**
 * Motet sample app - make the signing key
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Writes .keys/private.pem (the app's backend signs each person's token with
 * it; it never leaves this machine) and .keys/public.jwk.json (what the
 * organization's admin gives Motet), then prints the command that adds the
 * app as an identity provider.
 *
 * Usage: npm run keys
 */
import { generateKeyPairSync } from "node:crypto";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";

const dir = new URL("../.keys/", import.meta.url);
const privatePath = new URL("private.pem", dir);
const publicPath = new URL("public.jwk.json", dir);

if (existsSync(privatePath)) {
  console.log(".keys/private.pem is already there; delete .keys/ to make a new key.");
} else {
  mkdirSync(dir, { recursive: true });
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  writeFileSync(privatePath, privateKey.export({ type: "pkcs8", format: "pem" }), { mode: 0o600 });
  writeFileSync(publicPath, JSON.stringify({ ...publicKey.export({ format: "jwk" }), kid: "sample-1", alg: "EdDSA", use: "sig" }, null, 2));
  console.log("Wrote .keys/private.pem and .keys/public.jwk.json.");
}

console.log(`
As an admin of your organization, add the app as an identity provider:

  motet identity-providers add sample-app \\
    --issuer https://sample-app.example \\
    --audience sample-app \\
    --public-key-file .keys/public.jwk.json \\
    --project default \\
    --surface demo_chat \\
    --origin http://localhost:5199
`);
