# Generate Helmfile from Docker Compose

[`generate_helmfile_from_compose.py`](./scripts/generate_helmfile_from_compose.py) converts a Docker Compose project into an equivalent [Helmfile](https://helmfile.readthedocs.io/en/latest/) setup including per-service values. For CI integration, a reusable GitHub workflow is provided.

## Usage

```
> ./generate_helmfile_from_compose.py -h
usage: generate_helmfile_from_compose.py [-h] [--chart-map CHART_MAP] [--env-file ENV_FILE] [--profile PROFILES] [--active-profiles-only] [--output-dir OUTPUT_DIR] [--dry-run] [-v] compose_file

Convert Compose services to Helmfile.

positional arguments:
  compose_file          top-level Docker Compose file

options:
  -h, --help            show this help message and exit
  --chart-map CHART_MAP
                        explicit service-to-OCI-chart mappings
  --env-file ENV_FILE   Compose environment file (default: .env beside compose_file)
  --profile PROFILES    default Compose profile (repeatable; overridden by COMPOSE_PROFILES)
  --active-profiles-only
                        export only the active Compose profiles instead of every profile
  --output-dir OUTPUT_DIR
                        output directory (default: ./helm-output)
  --dry-run             print output without writing files
  -v, --verbose         print conversion details
```

### Chart Map

A special chart map file can be passed to the generator via `--chart-map CHART_MAP`, providing a way to override the default generation rules for specific services.

| Parameter | Description |
| --- | --- |
| `excluded_profiles` | excludes services in these Compose profiles, even if active |
| `services._defaults` | defaults for all service mapping keys below; deep-merged with service-specific settings taking precedence; lists are replaced |
| `services.<compose-service-name>.inherit_defaults` | defaults to `true`; set to `false` to ignore all `_defaults` settings for this service |
| `services.<compose-service-name>.chart/version` | overrides the chart and version derived from the service's image |
| `services.<compose-service-name>.values` | deep-merges into the release's Helm values |
| `services.<compose-service-name>.port_policies.<compose-source-port>` | sets the port policy for a Compose published port |
| | `hostPort` (default): maps a Compose published host port to a `hostPort` |
| | `nodePort`: maps a Compose published host port to a `nodePort` |
| `services.<compose-service-name>.volume_policies.<mount-target>` | sets the volume policy for a bind mount |
| | `copy` (default): copies the source to the Helmfile bundle; mounts as `configMap` (text files < 256 KiB) or `hostPath` |
| | `bind`: mounts the source from `${PROJECT_PATH}` on the node as `hostPath`; needed for writable or shared mounts |
| `services.<compose-service-name>.ros_params` | overrides single ROS parameters of the mounted parameter file; appended under the original node selectors so they override the copied file; values may use Compose interpolation such as `${VAR:-default}` |
| `volumes._defaults` | defaults for the volume settings below; volume-specific settings take precedence |
| `volumes.<compose-volume-name>.size` | requested storage of the PersistentVolumeClaim (default: `10Gi`) |
| `volumes.<compose-volume-name>.storage_class` | StorageClass of the PersistentVolumeClaim (default: the cluster's default StorageClass) |
| `volumes.<compose-volume-name>.access_mode` | access mode of the PersistentVolumeClaim (default: `ReadWriteOnce`, which allows all pods on one node to share the claim) |

```yaml
excluded_profiles: []

services: {}
  # <compose-service-name>:
  #   chart: <oci-chart-url>
  #   version: <chart-version>
  #   values:
  #     <chart-key>: <value>
  #     openadservice:
  #       <openadservice-key>: <value>
  #   port_policies:
  #     <compose-source-port>: hostPort|nodePort
  #   volume_policies:
  #     <mount-target>: copy|bind
  #   ros_params:
  #     <ros-parameter-name>: <value>
  # --- for example ---
  # zenoh-router:
  #   chart: oci://ghcr.io/openads-project/openads-helm/zenoh-router
  #   version: 0.2.13-1
  #   values:
  #     allowedRosTopics: [/tf]
  #   port_policies:
  #     7447: nodePort
  # talker:
  #   chart: oci://ghcr.io/openads-project/openads-helm/openadservice
  #   version: 1.3.1
  #   values:
  #     gpu: true
  # perception.point-cloud-object-detection:
  #   ros_params:
  #     prediction.server_url: ${TRITON_HOST:-triton-server}:8001
  # monitoring.rviz-carla:
  #   volume_policies:
  #     /docker-ros/ws/monitoring-volume: bind

volumes: {}
  # <compose-volume-name>:
  #   size: <storage-quantity>
  #   storage_class: <storage-class-name>
  #   access_mode: ReadWriteOnce|ReadOnlyMany|ReadWriteMany|ReadWriteOncePod
  # --- for example ---
  # _defaults:
  #   storage_class: local-path
  # postgres-data:
  #   size: 50Gi
```

### Volumes

| Compose | Helmfile |
| --- | --- |
| bind mount | `configMap` or `hostPath`, see `volume_policies` above |
| `image` volume | `image` volume |
| named volume | PersistentVolumeClaim `${DEPLOYMENT_PREFIX}-<compose-volume-name>`, created by the release `${DEPLOYMENT_PREFIX}-volumes` while any service mounting it is enabled; services share one claim per volume |
| `external` named volume | existing PersistentVolumeClaim named after the volume's Compose `name`; not created |
| anonymous volume, `tmpfs` | not converted; reported as a warning |

Claims are annotated with `helm.sh/resource-policy: keep`, so their data survives an uninstall like with `docker compose down` without `--volumes`; delete a claim with `kubectl delete pvc <name>`. Mounting claims requires service charts based on `openadservice` >= 1.3.1; named volumes of services with older charts are not converted and reported as a warning.

## CI Integration

For CI integration, a reusable GitHub workflow ([`reusable-helmfile-oci.yml`](../../.github/workflows/reusable-helmfile-oci.yml)) and GitLab template ([`reusable-helmfile-oci.yml`](../../.gitlab-ci/reusable-helmfile-oci.yml)) are provided that run the generator and publish the generated Helmfile setup as OCI bundle `<registry>/<repository>/helmfile:<ref>`. See [openadsim](https://github.com/openads-project/openadsim/blob/main/.github/workflows/helmfile-oci.yml) for an integration example.

Bundles older than one month, except `main` and `vX.Y.Z`, can be deleted with [`reusable-helmfile-cleanup.yml`](../../.github/workflows/reusable-helmfile-cleanup.yml) or a matching GitLab cleanup policy.
