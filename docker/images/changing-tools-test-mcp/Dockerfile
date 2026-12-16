FROM node:20-bookworm-slim

ENV NODE_ENV=production

# The test server is one script with no npm dependencies: nothing is installed at build or at run.
COPY docker/images/changing-tools-test-mcp/server.js /usr/local/bin/changing-tools-test-mcp
RUN chmod 0755 /usr/local/bin/changing-tools-test-mcp
