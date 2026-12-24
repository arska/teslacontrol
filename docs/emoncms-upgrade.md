# Upgrading emoncms

Renovate opens the pull requests. Each one builds the image and runs
`emoncms/docker/smoke-test.sh`: it writes a feed and a user with the image that
production runs now, starts the new image on the same database, and checks the
data, history, API keys, login and main pages. Schema changes are applied when
the container starts. There is no way back for the schema, so a downgrade needs
a database restore.

## Moving to emoncms 12

Remove `escape-process-badges.patch` and its two lines in the Dockerfile: 12.2.5 and
later contain that fix, and the build stops while the patch is still there.

emoncms 12 uses Bootstrap 5 and needs matching modules. `GRAPH_VERSION`,
`DASHBOARD_VERSION` and `APP_VERSION` in the Dockerfile are the last releases for
emoncms 11, so change all four versions together. To try it locally:

```bash
docker build -t emoncms:12 emoncms/docker \
  --build-arg EMONCMS_VERSION=12.2.6 --build-arg GRAPH_VERSION=3.5.1 \
  --build-arg DASHBOARD_VERSION=4.2.1 --build-arg APP_VERSION=3.8.7
emoncms/docker/smoke-test.sh emoncms:12
```

On an ARM Mac the published image does not start under emulation. Build the
current versions from `main` and pass that image as the second argument.

The test does not look at the pages. Check your own dashboards, graphs and apps
in a browser before merging, because the layout is what changed most.
