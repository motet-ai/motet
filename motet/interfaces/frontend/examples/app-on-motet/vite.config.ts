import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const here = path.dirname(fileURLToPath(import.meta.url));
// Inside the Motet repository the two packages are read from their source; anywhere else they come from npm.
const inRepo = (name: string) => path.resolve(here, "../../packages", name, "src");
const alias = existsSync(inRepo("motet-client"))
  ? { "@motet/client": inRepo("motet-client"), "@motet/react": inRepo("motet-react") }
  : {};

export default defineConfig({
  plugins: [react()],
  resolve: { alias },
  server: {
    port: 5199,
    strictPort: true,
    // The app's own backend (server.mjs), which signs the person's token.
    proxy: { "/session": "http://localhost:5198" },
  },
});
