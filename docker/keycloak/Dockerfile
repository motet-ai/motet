# Keycloak for Motet. Two targets:
#   hosted  the deployer's (--target hosted): a server optimized for production
#           mode (`start --optimized`), with Postgres, the features and a
#           single node's local cache fixed at build time
#   local   the default, the local and test stacks': development mode (start-dev)
FROM quay.io/keycloak/keycloak:26.8.2 AS hosted
COPY realm-motet.json /opt/keycloak/data/import/realm-motet.json
# The Motet sign-in theme (the realm's loginTheme)
COPY themes /opt/keycloak/themes
RUN /opt/keycloak/bin/kc.sh build --db=postgres --features=organization,scripts --cache=local
ENTRYPOINT ["/opt/keycloak/bin/kc.sh"]
CMD ["start", "--optimized", "--import-realm"]

FROM quay.io/keycloak/keycloak:26.8.2 AS local
COPY realm-motet.json /opt/keycloak/data/import/realm-motet.json
# The Motet sign-in theme (the realm's loginTheme)
COPY themes /opt/keycloak/themes
ENTRYPOINT ["/opt/keycloak/bin/kc.sh"]
CMD ["start-dev", "--import-realm", "--features=organization,scripts", "--http-enabled=true", "--hostname-strict=false"]
