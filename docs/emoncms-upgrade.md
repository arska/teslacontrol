# Upgrading emoncms

Renovate opens the pull requests. Each one builds the image and runs
`emoncms/docker/smoke-test.sh`: it writes a feed and a user with the image that
production runs now, starts the new image on the same database, and checks the
data, history, API keys, login and main pages. Schema changes are applied when
the container starts. There is no way back for the schema, so a downgrade needs
a database restore.

## Trying a version locally

```bash
docker build -t emoncms:new emoncms/docker --build-arg EMONCMS_VERSION=<version>
emoncms/docker/smoke-test.sh emoncms:new
```

On an ARM Mac the published image does not start under emulation. Build the
current versions from `main` and pass that image as the second argument.

The test does not look at the pages. After a major version, open the inputs and
feeds pages in a browser. The graph, dashboard and app modules have their own
versions in the Dockerfile; a major version of emoncms may need newer ones.

The build stops when `route-query-name.patch` no longer applies. Then check whether
upstream fixed it: the smoke test covers it with `q%00`.
