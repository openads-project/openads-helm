import io
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from generate_helmfile_from_compose import (
    ChartRef,
    ChartUnavailableError,
    ComposeToHelmfileConverter,
    ConversionError,
    ConvertedService,
)


class HostEnvironmentRenderingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        chart_map = root / "chart-map.yaml"
        chart_map.write_text(
            'services:\n  carla-server:\n    chart: oci://example.test/carla-server\n    version: 1.0.0\n'
            '  carla-ros-bridge:\n    chart: oci://example.test/carla-ros-bridge\n    version: 1.0.0\n'
        )
        self.converter = ComposeToHelmfileConverter(
            compose_file=root / "compose.yml",
            profiles=[],
            output_dir=root / "output",
            env_file=root / ".env",
            chart_map=chart_map,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_empty_compose_default_reads_runtime_environment(self) -> None:
        expression = self.converter._compose_expression("${SPAWN_POINT:-}")

        self.assertEqual(expression, '(default "" (env "SPAWN_POINT"))')

    def test_project_without_chart_map_reads_runtime_environment(self) -> None:
        root = Path(self.temp_dir.name)
        generic = ComposeToHelmfileConverter(
            compose_file=root / "compose.yml", profiles=[],
            output_dir=root / "plain", env_file=root / ".env",
        )
        service = ConvertedService(
            name="api", release_name="api",
            chart=ChartRef("oci://example.test/api", "1.0.0"),
            values_dir="api",
        )
        self.assertIn(
            '{{ printf "%s-api" (env "DEPLOYMENT_PREFIX") | trimPrefix "-" }}',
            generic._render_helmfile([service]),
        )
        values = generic._render_values(service)
        self.assertIn('namePrefix: {{ env "DEPLOYMENT_PREFIX" | quote }}', values)
        self.assertIn('{{- if env "NODE" }}', values)
        self.assertEqual(
            generic._chart_ref("api", "ghcr.io/example/api:v1.2.3").version,
            "1.2.3",
        )

    def test_gitlab_image_uses_project_chart_without_version_prefix(self) -> None:
        repository = "some/path/some_repository"
        for registry in ("gitlab.example.de:5050", "registry.gitlab.com"):
            with self.subTest(registry=registry):
                self.assertEqual(
                    self.converter._chart_ref(
                        "repository", f"{registry}/{repository}:v1.0.2",
                    ),
                    ChartRef(
                        f"oci://{registry}/{repository}/helm/some-repository",
                        "1.0.2",
                    ),
                )

    def test_latest_image_uses_newest_main_chart(self) -> None:
        tags = ["1.10.0-main", "1.9.0-main", "2.0.0", "2.0.0-feature", "latest"]
        with patch.object(self.converter, "_registry_tags", return_value=tags) as registry:
            for image in (
                "ghcr.io/example/api_server:latest",
                "ghcr.io/example/api_server:latest-slim",
            ):
                self.assertEqual(
                    self.converter._chart_ref("api", image),
                    ChartRef("oci://ghcr.io/example/api_server/helm/api-server", "1.10.0-main"),
                )
        registry.assert_called_with("example/api_server/helm/api-server")

    def test_latest_image_without_main_chart_is_unavailable(self) -> None:
        with (
            patch.object(self.converter, "_registry_tags", return_value=["1.0.0"]),
            self.assertRaisesRegex(ChartUnavailableError, "no -main chart"),
        ):
            self.converter._chart_ref("api", "ghcr.io/example/api:latest")

    def test_branch_image_is_not_treated_as_latest(self) -> None:
        with patch.object(self.converter, "_registry_tags") as registry:
            self.assertEqual(
                self.converter._chart_ref("api", "ghcr.io/example/api:latest_feature_ci").version,
                "latest_feature_ci",
            )
        registry.assert_not_called()

    def test_rejects_unknown_chart_map_keys(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "legacy-chart-map.yaml"
        chart_map.write_text("deployment:\n  name_prefix_env: DEPLOYMENT_PREFIX\n")
        with self.assertRaisesRegex(ConversionError, "unknown chart map keys: deployment"):
            ComposeToHelmfileConverter(
                compose_file=root / "compose.yml", profiles=[],
                output_dir=root / "output", chart_map=chart_map,
            )

    def test_rejects_unknown_service_keys(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "legacy-chart-map.yaml"
        chart_map.write_text("services:\n  api:\n    dependency_port_env: API_PORT\n")
        with self.assertRaisesRegex(ConversionError, "api: unknown service keys: dependency_port_env"):
            ComposeToHelmfileConverter(
                compose_file=root / "compose.yml", profiles=[],
                output_dir=root / "output", chart_map=chart_map,
            )

    def test_compose_default_is_preserved(self) -> None:
        expression = self.converter._compose_expression("${MAP:-campus}")

        self.assertEqual(expression, '(default "campus" (env "MAP"))')

    def test_ports_default_to_host_ports_and_keep_internal_access(self) -> None:
        ports, expose = self.converter._ports({
            "ports": [
                {"target": 7502, "published": "7502", "protocol": "udp"},
                {"target": 80, "published": "8080"},
                {"target": 7447},
            ],
            "expose": [80, "7502/udp", 9000, "9001/udp"],
        })
        self.assertEqual(ports, [
            {"targetPort": 7502, "hostPort": 7502, "protocol": "UDP"},
            {"targetPort": 80, "hostPort": 8080, "protocol": "TCP"},
        ])
        self.assertEqual(expose, [
            {"targetPort": 80, "protocol": "TCP"},
            {"targetPort": 7447, "protocol": "TCP"},
            {"targetPort": 7502, "protocol": "UDP"},
            {"targetPort": 9000, "protocol": "TCP"},
            {"targetPort": 9001, "protocol": "UDP"},
        ])
        self.assertEqual(self.converter._ports({}), ([], []))

    def test_chart_map_port_policies_match_published_port_for_all_protocols(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "ports.yaml"
        chart_map.write_text(
            "services:\n  api:\n    port_policies:\n"
            "      30502: nodePort\n      '8080': hostPort\n"
            "  other:\n    port_policies: {}\n"
        )
        converter = ComposeToHelmfileConverter(
            compose_file=root / "compose.yml", profiles=[],
            output_dir=root / "output", chart_map=chart_map,
        )
        service = {"image": "example.test/api:1", "ports": [
            {"target": 7502, "published": "30502", "protocol": "udp"},
            {"target": 7502, "published": "30502", "protocol": "tcp"},
            {"target": 80, "published": "8080"},
        ]}
        expected = [
            {"targetPort": 80, "hostPort": 8080, "protocol": "TCP"},
            {"targetPort": 7502, "nodePort": 30502, "protocol": "TCP"},
            {"targetPort": 7502, "nodePort": 30502, "protocol": "UDP"},
        ]
        with (
            patch.object(converter, "_chart_ref", return_value=ChartRef("oci://example.test/api", "1")),
            patch.object(converter, "_chart_defaults", return_value={}),
        ):
            self.assertEqual(converter._convert_service("api", service).values["ports"], expected)
        other_ports, _ = converter._ports(service, "other")
        self.assertTrue(all("hostPort" in port for port in other_ports))

    def test_port_default_comparison_preserves_exposure_mode(self) -> None:
        service = {"image": "example.test/api:1", "ports": [
            {"target": 80, "published": "30080"},
        ]}
        expected = [{"targetPort": 80, "hostPort": 30080, "protocol": "TCP"}]
        for mode in ("hostPort", "nodePort"):
            with (
                self.subTest(mode=mode),
                patch.object(self.converter, "_chart_ref", return_value=ChartRef("oci://example.test/api", "1")),
                patch.object(self.converter, "_chart_defaults", return_value={
                    "ports": [{"targetPort": 80, mode: 30080}],
                }),
            ):
                values = self.converter._convert_service("api", service).values
                if mode == "hostPort":
                    self.assertNotIn("ports", values)
                else:
                    self.assertEqual(values["ports"], expected)

    def test_published_ports_preserve_chart_exposure_and_deduplicate_internal_ports(self) -> None:
        service = {
            "image": "example.test/api:1",
            "ports": [
                {"target": 80, "published": "18080"},
                {"target": 80, "published": "28080"},
                {"target": 80, "published": "18080", "protocol": "udp"},
            ],
            "expose": [80],
        }
        with (
            patch.object(self.converter, "_chart_ref", return_value=ChartRef("local", "1")),
            patch.object(self.converter, "_chart_defaults", return_value={
                "expose": [{"targetPort": 7447}],
            }),
        ):
            values = self.converter._convert_service("api", service).values
        self.assertEqual(values["expose"], [
            {"targetPort": 7447},
            {"targetPort": 80, "protocol": "TCP"},
            {"targetPort": 80, "protocol": "UDP"},
        ])
        self.assertEqual(len(values["ports"]), 3)

    def test_rejects_invalid_port_policies(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "ports.yaml"
        for policies in (
            None, [], [7502], [{7502: "nodePort"}],
            {7502: "invalid"}, {0: "hostPort"}, {65536: "hostPort"},
            {True: "hostPort"}, {7502.5: "hostPort"}, {"bad": "nodePort"},
            {7502: []}, {7502: "nodePort", "7502": "hostPort"},
        ):
            with self.subTest(policies=policies):
                chart_map.write_text(yaml.safe_dump({"services": {"api": {"port_policies": policies}}}))
                with self.assertRaises(ConversionError):
                    ComposeToHelmfileConverter(
                        compose_file=root / "compose.yml", profiles=[],
                        output_dir=root / "output", chart_map=chart_map,
                    )

    def test_repeated_host_variable_reads_runtime_environment(self) -> None:
        expression = self.converter._compose_expression(
            "${CUSTOM_OPENDRIVE:-${MAP:-}}"
        )

        self.assertEqual(
            expression,
            '(default (default "" (env "MAP")) (env "CUSTOM_OPENDRIVE"))',
        )

    def test_deployment_environment_and_release_prefix_are_runtime_values(self) -> None:
        service = ConvertedService(
            name="carla-server",
            release_name="carla-server",
            chart=ChartRef("oci://example.test/carla-server", "1.0.0"),
            values_dir="carla-simulation/carla-server",
            profiles=("carla",),
        )
        helmfile = self.converter._render_helmfile([service])
        self.assertIn(
            '{{ printf "%s-carla-server" (env "DEPLOYMENT_PREFIX") | trimPrefix "-" }}',
            helmfile,
        )
        self.assertIn("values: [carla-simulation/carla-server/values.yaml.gotmpl]", helmfile)
        self.assertIn("environments/services.yaml.gotmpl", helmfile)
        self.assertIn("condition: serviceEnabled.carla-server.enabled", helmfile)
        selection = self.converter._render_services([service])
        self.assertIn('(has "carla" $selectedProfiles)', selection)
        values = self.converter._render_values(service)
        self.assertIn('namePrefix: {{ env "DEPLOYMENT_PREFIX" | quote }}', values)
        self.assertIn('{{- if env "NODE" }}', values)
        self.assertIn('kubernetes.io/hostname: {{ env "NODE" | quote }}', values)

    def test_empty_service_values_still_render_as_a_mapping(self) -> None:
        service = ConvertedService(
            name="zenoh-router",
            release_name="zenoh-router",
            chart=ChartRef("oci://example.test/zenoh-router", "1.0.0"),
            values_dir="openadstack/essentials/zenoh-router",
        )

        values = self.converter._render_values(service)
        self.assertTrue(values.startswith("openadservice:\n  namePrefix:"))
        self.assertNotIn("openadservice: {}", values)

    def test_colliding_compose_names_keep_their_prefixes(self) -> None:
        self.converter.raw_services = {
            "carla.simulation-adapter": {"profiles": ["carla"]},
            "sumo.simulation-adapter": {"profiles": ["sumo"]},
            "control.ackermann-trajectory-control": {"profiles": ["planning"]},
        }
        self.assertEqual(
            self.converter._release_name("carla.simulation-adapter"),
            "carla-simulation-adapter",
        )
        self.assertEqual(
            self.converter._release_name("sumo.simulation-adapter"),
            "sumo-simulation-adapter",
        )
        self.assertEqual(
            self.converter._release_name("control.ackermann-trajectory-control"),
            "ackermann-trajectory-control",
        )

    def test_carla_host_env_is_independent_of_dependency(self) -> None:
        service = ConvertedService(
            name="carla-client",
            release_name="carla-client",
            chart=ChartRef("oci://example.test/carla-client", "1.0.0"),
            values_dir="carla-simulation/carla-client",
            values={
                "dependsOn": [{"host": "carla-server", "port": 2000}],
            },
            runtime_environment={"CARLA_HOST": "${CARLA_HOST:-carla-server}"},
        )
        values = self.converter._render_values(service)
        self.assertIn("host: carla-server", values)
        self.assertIn("port: 2000", values)
        self.assertNotIn("prefix:", values)
        self.assertIn(
            'CARLA_HOST: {{ (default "carla-server" (env "CARLA_HOST")) | quote }}',
            values,
        )
        self.assertNotIn("envHostPrefixKeys", values)

    def test_bridge_host_runtime_override_survives_chart_defaults(self) -> None:
        service_name = "carla-ros-bridge"
        self.converter.raw_services[service_name] = {
            "environment": {
                "HOST": "${CARLA_HOST:-carla-server}",
                "PORT": "${CARLA_PORT:-2000}",
            }
        }
        resolved = {
            "image": "example.test/bridge:1",
            "environment": {"HOST": "carla-server", "PORT": "2000"},
        }
        defaults = {
            "name": service_name,
            "image": resolved["image"],
            "env": resolved["environment"],
        }
        with (
            patch.object(
                self.converter, "_chart_ref",
                return_value=ChartRef("oci://example.test/bridge", "1.0.0"),
            ),
            patch.object(self.converter, "_chart_defaults", return_value=defaults),
        ):
            converted = self.converter._convert_service(service_name, resolved)

        values = self.converter._render_values(converted)
        self.assertIn('HOST: {{ (default "carla-server" (env "CARLA_HOST")) | quote }}', values)
        self.assertIn('PORT: {{ (default "2000" (env "CARLA_PORT")) | quote }}', values)

    def test_parameter_file_uses_chart_mount_default_and_preserves_custom_paths(self) -> None:
        source = self.converter.compose_dir / "params.yaml"
        source.write_text('/**:\n  ros__parameters:\n    use_sim_time: true\n')
        default_path = "/config/params.yml"
        for target, chart_mount_path in (
            (default_path, default_path),
            ("/params.yml", default_path),
            (default_path, None),
        ):
            with self.subTest(target=target, chart_mount_path=chart_mount_path):
                service = {
                    "image": "example.test/service:1",
                    "environment": {"PARAMS": target},
                    "volumes": [{"type": "bind", "source": str(source), "target": target}],
                }
                self.converter.raw_services["service"] = service
                defaults = {
                    "name": "service", "image": service["image"],
                    "env": {"PARAMS": default_path},
                    "rosParamFileMountPath": chart_mount_path,
                }
                with (
                    patch.object(self.converter, "_chart_ref", return_value=ChartRef(
                        "oci://example.test/service", "1.0.0",
                    )),
                    patch.object(self.converter, "_chart_defaults", return_value=defaults),
                ):
                    converted = self.converter._convert_service("service", service)
                values = self.converter._render_values(converted)
                self.assertEqual(converted.param_source, source)
                self.assertIn('readFile "params.yml"', values)
                if target == chart_mount_path:
                    self.assertNotIn("rosParamFileMountPath:", values)
                else:
                    self.assertEqual(converted.values["rosParamFileMountPath"], target)
                if target == default_path:
                    self.assertNotIn("PARAMS", converted.values.get("env", {}))
                else:
                    self.assertEqual(converted.values["env"]["PARAMS"], target)

    def test_ros_params_are_appended_to_parameter_file(self) -> None:
        source = self.converter.compose_dir / "params.yml"
        source.write_text('/**:\n  ros__parameters:\n    server_url: "server:8001"\n')
        service = {
            "image": "example.test/service:1",
            "volumes": [{"type": "bind", "source": str(source), "target": "/params.yml"}],
        }
        self.converter.raw_services["service"] = service
        self.converter.service_mappings = {"service": {"ros_params": {
            "server_url": "${SERVER_HOST:-server}:8001",
            "timeout_s": 5.0,
            "retries": 3,
            "freeze": "${FREEZE:-false}",
            "update": "${UPDATE:-true}",
            "input_topics": '${INPUT_TOPICS:-["/lidar", "/camera"]}',
            "empty_topics": "${EMPTY_TOPICS:-[]}",
        }}}
        defaults = {"name": "service", "image": service["image"], "rosParamFileMountPath": "/params.yml"}
        with (
            patch.object(self.converter, "_chart_ref", return_value=ChartRef(
                "oci://example.test/service", "1.0.0",
            )),
            patch.object(self.converter, "_chart_defaults", return_value=defaults),
        ):
            converted = self.converter._convert_service("service", service)
        values = self.converter._render_values(converted)
        self.assertIn(
            '  rosParamFileData: |\n'
            '{{ readFile "params.yml" | indent 4 }}\n'
            "    /**:\n"
            "      ros__parameters:\n"
            '        server_url: {{ (printf "%s%s" (default "server" (env "SERVER_HOST")) ":8001") | quote }}\n'
            "        timeout_s: 5.0\n"
            "        retries: 3\n"
            '        freeze: {{ (default "false" (env "FREEZE")) }}\n'
            '        update: {{ (default "true" (env "UPDATE")) }}\n',
            values,
        )

        self.assertIn(
            'input_topics: {{ (default "[\\"/lidar\\", \\"/camera\\"]" (env "INPUT_TOPICS")) | mustFromJson | toJson }}',
            values,
        )
        self.assertIn(
            'empty_topics: {{ (default "[]" (env "EMPTY_TOPICS")) | mustFromJson | toJson }}',
            values,
        )

        for selector in ("/**/*", "/understanding/simple_object_tracking"):
            with self.subTest(selector=selector):
                source.write_text(f"{selector}:\n  ros__parameters:\n    input_topics: [/old]\n")
                scoped_values = self.converter._render_values(converted)
                self.assertIn(f"    {selector}:\n      ros__parameters:\n", scoped_values)
                self.assertNotIn("    /**:\n", scoped_values)

    def test_ros_params_require_parameter_file(self) -> None:
        service = {"image": "example.test/service:1"}
        self.converter.raw_services["service"] = service
        self.converter.service_mappings = {"service": {"ros_params": {"a": 1}}}
        with (
            patch.object(self.converter, "_chart_ref", return_value=ChartRef(
                "oci://example.test/service", "1.0.0",
            )),
            patch.object(self.converter, "_chart_defaults", return_value={}),
            self.assertRaisesRegex(ConversionError, "service: ros_params require"),
        ):
            self.converter._convert_service("service", service)

    def test_carla_dependency_uses_compose_service_name(self) -> None:
        self.converter.raw_services = {"carla-server": {"image": "example.test/carla"}}
        with (
            patch.object(
                self.converter,
                "_chart_ref",
                return_value=ChartRef("oci://example.test/carla-server", "1.0.0"),
            ),
            patch.object(self.converter, "_chart_defaults", return_value={"expose": []}),
            patch.object(
                self.converter,
                "_ports",
                return_value=([], [{"targetPort": 2000, "protocol": "TCP"}]),
            ),
        ):
            checks = self.converter._depends_on({"depends_on": ["carla-server"]})

        self.assertEqual(checks, [{"host": "carla-server", "port": 2000}])

    def test_dependency_uses_generated_service_name_and_tcp_exposure(self) -> None:
        self.converter.raw_services = {
            "drivers.zed-camera.mediamtx": {
                "image": "example.test/mediamtx:1",
                "expose": ["8554/tcp", "8000/udp", "8001/udp"],
            },
        }
        with (
            patch.object(self.converter, "_chart_ref", return_value=ChartRef("local", "1")),
            patch.object(self.converter, "_chart_defaults", return_value={}),
        ):
            checks = self.converter._depends_on({"depends_on": ["drivers.zed-camera.mediamtx"]})
        self.assertEqual(checks, [{"host": "mediamtx", "port": 8554}])

    def test_environment_keeps_compose_source_order(self) -> None:
        self.converter.raw_services["bridge"] = {
            "environment": {
                "USE_SIM_TIME": "${USE_SIM_TIME:-true}",
                "HOST": "${CARLA_HOST:-carla-server}",
                "PORT": "${CARLA_PORT:-2000}",
            }
        }
        resolved = {"environment": {
            "HOST": "carla-server", "PORT": "2000", "USE_SIM_TIME": "true",
        }}
        defaults = {"env": {"HOST": "carla-server", "PORT": "2000"}}

        environment = self.converter._environment("bridge", resolved, defaults)

        self.assertEqual(list(environment), ["USE_SIM_TIME", "HOST", "PORT"])

    def test_environment_keeps_chart_default_service_hosts(self) -> None:
        self.converter.raw_services = {"bridge": {}, "carla-server": {}, "triton-server": {}}
        resolved = {"environment": {
            "CARLA_HOST": "carla-server",
            "TRITON_SERVER_URL": "triton-server:8001",
            "LOG_LEVEL": "info",
        }}
        defaults = {"env": resolved["environment"]}

        environment = self.converter._environment("bridge", resolved, defaults)

        self.assertEqual(environment, {
            "CARLA_HOST": "carla-server", "TRITON_SERVER_URL": "triton-server:8001",
        })

    def test_chart_defaults_include_bundled_base_and_service_overrides(self) -> None:
        base_values = {
            "env": {
                "RMW_IMPLEMENTATION": "rmw_zenoh_cpp",
                "RUST_LOG": "zenoh=warn",
                "ZENOH_ROUTER_CHECK_ATTEMPTS": 0,
            }
        }
        parent_values = {"openadservice": {"env": {"RUST_LOG": "zenoh=debug"}}}

        def add_file(archive, name, content):
            data = content.encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))

        def fetch(command, **kwargs):
            destination = Path(command[command.index("--destination") + 1])
            with tarfile.open(destination / "service-1.0.0.tgz", "w:gz") as archive:
                add_file(archive, "service/Chart.yaml", yaml.safe_dump({
                    "name": "service", "dependencies": [{"name": "openadservice"}],
                }))
                add_file(archive, "service/values.yaml", yaml.safe_dump(parent_values))
                if bundled:
                    child_data = io.BytesIO()
                    with tarfile.open(fileobj=child_data, mode="w:gz") as child:
                        add_file(child, "openadservice/Chart.yaml", "name: openadservice\n")
                        add_file(child, "openadservice/values.yaml", yaml.safe_dump(base_values))
                    child_bytes = child_data.getvalue()
                    entry = tarfile.TarInfo("service/charts/openadservice-1.3.2.tgz")
                    entry.size = len(child_bytes)
                    archive.addfile(entry, io.BytesIO(child_bytes))
                else:
                    add_file(archive, "service/charts/openadservice/Chart.yaml", "name: openadservice\n")
                    add_file(archive, "service/charts/openadservice/values.yaml", yaml.safe_dump(base_values))

        chart = ChartRef("oci://example.test/service", "1.0.0")
        for bundled in (False, True):
            with self.subTest(bundled=bundled):
                self.converter.chart_values_cache.clear()
                with patch("generate_helmfile_from_compose.subprocess.run", side_effect=fetch) as download:
                    defaults = self.converter._chart_defaults(chart)
                    self.assertEqual(self.converter._chart_defaults(chart), defaults)
                download.assert_called_once()
                self.assertEqual(defaults["env"], {
                    **base_values["env"], "RUST_LOG": "zenoh=debug",
                })
                self.converter.raw_services["service"] = {"environment": {
                    **base_values["env"], "RUST_LOG": "${RUST_LOG:-zenoh=warn}",
                }}
                environment = self.converter._environment(
                    "service", {"environment": base_values["env"]}, defaults,
                )
                self.assertEqual(environment, {"RUST_LOG": "zenoh=warn"})
                self.converter.raw_services["service"] = {"environment": {
                    "RMW_IMPLEMENTATION": "rmw_fastrtps_cpp",
                }}
                self.assertEqual(self.converter._environment(
                    "service", self.converter.raw_services["service"], defaults,
                ), {"RMW_IMPLEMENTATION": "rmw_fastrtps_cpp"})

    def test_missing_chart_remains_chart_unavailable(self) -> None:
        with (
            patch("generate_helmfile_from_compose.subprocess.run", side_effect=subprocess.CalledProcessError(
                1, ["helm", "pull"], stderr="manifest unknown",
            )),
            self.assertRaises(ChartUnavailableError),
        ):
            self.converter._chart_defaults(ChartRef("oci://example.test/missing", "1.0.0"))

    def test_compose_source_override_tag_keeps_replacement_profiles(self) -> None:
        self.converter.compose_file.write_text(
            "services:\n"
            "  carla-server:\n"
            "    profiles: [carla]\n"
            "  carla-server-offscreen:\n"
            "    extends:\n"
            "      service: carla-server\n"
            "    profiles: !override [donotuse]\n",
            encoding="utf-8",
        )

        services = self.converter._discover_raw_services()

        self.assertEqual(services["carla-server-offscreen"]["profiles"], ["donotuse"])

    def test_optional_opendrive_mount_stays_runtime_configurable(self) -> None:
        root = self.converter.compose_dir
        source_file = root / "carla-simulation/carla_ros_bridge/docker-compose.yml"
        source_file.parent.mkdir(parents=True)
        source_file.touch()
        map_file = root / "scenarios/campus.xodr"
        map_file.parent.mkdir()
        map_file.write_text("map", encoding="utf-8")
        service_name = "carla-ros-bridge"
        self.converter.raw_services[service_name] = {
            "volumes": [
                "${CUSTOM_OPENDRIVE:+../../}"
                "${CUSTOM_OPENDRIVE:-/dev/null:/dev/null}"
                "${CUSTOM_OPENDRIVE:+:/opendrive.xodr}"
            ]
        }
        self.converter.raw_service_sources[service_name] = source_file
        resolved_service = {
            "image": "example.test/bridge:1",
            "volumes": [{
                "type": "bind", "source": str(map_file), "target": "/opendrive.xodr",
            }],
        }
        with patch.object(
            self.converter,
            "_chart_defaults",
            return_value={"name": service_name, "image": resolved_service["image"]},
        ):
            converted = self.converter._convert_service(service_name, resolved_service)

        self.assertEqual(len(converted.values["volumes"]), 1)
        self.assertNotIn("opendrive.xodr", converted.config_sources)
        values = self.converter._render_values(converted)
        self.assertIn("mountPath: /opendrive.xodr", values)
        self.assertIn('env "CUSTOM_OPENDRIVE"', values)
        self.assertIn('requiredEnv "PROJECT_PATH"', values)

    def test_optional_bind_pattern_applies_to_another_service(self) -> None:
        source_file = self.converter.compose_dir / "openadstack/localization/docker-compose.yml"
        source_file.parent.mkdir(parents=True)
        source_file.touch()
        self.converter.raw_services["map-server"] = {
            "volumes": [
                "${CUSTOM_LANELET:+../../}"
                "${CUSTOM_LANELET:-/dev/null:/dev/null}"
                "${CUSTOM_LANELET:+:/lanelet/lanelet.osm}"
            ]
        }
        self.converter.raw_service_sources["map-server"] = source_file

        volumes = self.converter._runtime_volumes("map-server", {"volumes": []})

        self.assertEqual(len(volumes), 1)
        self.assertEqual(volumes[0]["mountPath"], "/lanelet/lanelet.osm")
        self.assertIn('env "CUSTOM_LANELET"', volumes[0]["hostPath"])

    def test_chart_map_volume_keeps_other_converted_mounts(self) -> None:
        service_name = "map-server"
        source_file = self.converter.compose_dir / "maps/docker-compose.yml"
        source_file.parent.mkdir()
        source_file.touch()
        self.converter.raw_services[service_name] = {
            "volumes": [
                "${CUSTOM_LANELET:+../}"
                "${CUSTOM_LANELET:-/dev/null:/dev/null}"
                "${CUSTOM_LANELET:+:/lanelet/lanelet.osm}"
            ]
        }
        self.converter.raw_service_sources[service_name] = source_file
        self.converter.chart_map["services"][service_name] = {
            "chart": "oci://example.test/map-server",
            "version": "1.0.0",
            "values": {"openadservice": {"volumes": [{
                "mountPath": "/data/maps", "hostPath": ".runtime/maps",
            }]}},
        }
        with patch.object(
            self.converter, "_chart_defaults",
            return_value={"name": service_name, "image": "example.test/map:1"},
        ):
            converted = self.converter._convert_service(
                service_name, {"image": "example.test/map:1", "volumes": []}
            )

        self.assertEqual(
            {volume["mountPath"] for volume in converted.values["volumes"]},
            {"/data/maps", "/lanelet/lanelet.osm"},
        )
        self.assertIn('requiredEnv "PROJECT_PATH"', self.converter._render_values(converted))

    def test_chart_map_values_are_release_values(self) -> None:
        self.converter.chart_map["services"]["router"] = {
            "chart": "oci://example.test/zenoh-router",
            "version": "1.0.0",
            "values": {
                "enableAccessControl": False,
                "openadservice": {"gpu": True},
            },
        }
        with patch.object(
            self.converter, "_chart_defaults",
            return_value={"name": "router", "image": "example.test/router:1"},
        ):
            converted = self.converter._convert_service(
                "router", {"image": "example.test/router:1"}
            )

        self.assertEqual(converted.values, {"gpu": True})
        self.assertEqual(converted.parent_values, {"enableAccessControl": False})
        values = self.converter._render_values(converted)
        self.assertTrue(values.startswith("openadservice:\n  namePrefix:"))
        self.assertIn("\n  gpu: true\n", values)
        self.assertTrue(values.endswith("\nenableAccessControl: false\n"))

    def test_chart_map_default_values_apply_to_unmapped_services_and_allow_overrides(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "defaults.yaml"
        default_values = {
            "openadservice": {
                "imagePullSecrets": [{"name": "shared"}],
                "env": {"SHARED": "default", "OVERRIDE": "default"},
            },
            "parentSetting": True,
        }
        chart_map.write_text(yaml.safe_dump({"services": {
            "_defaults": {"values": default_values},
            "custom": {"values": {"openadservice": {
                "imagePullSecrets": [],
                "env": {"OVERRIDE": "custom"},
            }}},
        }}))
        converter = ComposeToHelmfileConverter(
            compose_file=root / "compose.yml", profiles=[],
            output_dir=root / "output", chart_map=chart_map,
        )
        with patch.object(converter, "_chart_defaults", return_value={}):
            custom = converter._convert_service("custom", {"image": "ghcr.io/example/api:v1.0.0"})
            inherited = converter._convert_service("unmapped", {"image": "ghcr.io/example/api:v1.0.0"})

        self.assertEqual(custom.values["imagePullSecrets"], [])
        self.assertEqual(custom.values["env"], {"SHARED": "default", "OVERRIDE": "custom"})
        self.assertEqual(inherited.values["imagePullSecrets"], [{"name": "shared"}])
        self.assertEqual(inherited.values["env"]["OVERRIDE"], "default")
        self.assertEqual(custom.parent_values, {"parentSetting": True})
        self.assertEqual(inherited.parent_values, {"parentSetting": True})
        self.assertEqual(converter.service_mappings["_defaults"]["values"], default_values)
        self.assertIn("imagePullSecrets:", converter._render_values(inherited))

    def test_chart_map_defaults_support_all_service_keys(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "defaults.yaml"
        chart_map.write_text(yaml.safe_dump({"services": {
            "_defaults": {
                "chart": "oci://example.test/shared", "version": "1.0.0",
                "ros_params": {"shared": True, "timeout": 1},
                "port_policies": {8080: "nodePort", 9090: "nodePort"},
                "volume_policies": {"/data": "bind", "/config": "bind"},
            },
            "custom": {
                "version": "2.0.0",
                "ros_params": {"timeout": 2},
                "port_policies": {8080: "hostPort"},
                "volume_policies": {"/config": "copy"},
            },
        }}))
        converter = ComposeToHelmfileConverter(
            compose_file=root / "compose.yml", profiles=[],
            output_dir=root / "output", chart_map=chart_map,
        )
        params = root / "params.yml"
        params.write_text('/**:\n  ros__parameters:\n    original: true\n')
        service = {
            "image": "example.test/api:1",
            "ports": [{"target": 80, "published": "8080"},
                      {"target": 90, "published": "9090"}],
            "volumes": [{"type": "bind", "source": str(params), "target": "/params.yml"}],
        }
        for name, version, timeout, port_key, volume_policy in (
            ("unmapped", "1.0.0", 1, "nodePort", "bind"),
            ("custom", "2.0.0", 2, "hostPort", "copy"),
        ):
            with self.subTest(service=name), patch.object(converter, "_chart_defaults", return_value={}):
                converted = converter._convert_service(name, service)
                self.assertEqual(converted.chart, ChartRef("oci://example.test/shared", version))
                self.assertEqual(converted.values["ports"][0][port_key], 8080)
                self.assertEqual(converted.values["ports"][1]["nodePort"], 9090)
                self.assertEqual(converter._volume_policy(name, "/data"), "bind")
                self.assertEqual(converter._volume_policy(name, "/config"), volume_policy)
                rendered = converter._render_values(converted)
                self.assertIn("shared: true", rendered)
                self.assertIn(f"timeout: {timeout}", rendered)

    def test_service_can_disable_all_defaults(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "defaults.yaml"
        chart_map.write_text(yaml.safe_dump({"services": {
            "_defaults": {
                "chart": "oci://example.test/shared", "version": "1.0.0",
                "values": {"openadservice": {"imagePullSecrets": [{"name": "shared"}]}},
                "ros_params": {"shared": True},
                "port_policies": {8080: "nodePort"},
                "volume_policies": {"/data": "bind"},
            },
            "isolated": {
                "inherit_defaults": False,
                "values": {"openadservice": {"gpu": True}},
            },
            "inherited": {"inherit_defaults": True},
        }}))
        converter = ComposeToHelmfileConverter(
            compose_file=root / "compose.yml", profiles=[],
            output_dir=root / "output", chart_map=chart_map,
        )
        with patch.object(converter, "_chart_defaults", return_value={}):
            converted = converter._convert_service("isolated", {
                "image": "ghcr.io/example/api:v2.0.0",
                "ports": [{"target": 80, "published": "8080"}],
            })
        self.assertEqual(converted.chart, ChartRef("oci://ghcr.io/example/api/helm/api", "2.0.0"))
        self.assertTrue(converted.values["gpu"])
        self.assertNotIn("imagePullSecrets", converted.values)
        self.assertEqual(converted.values["ports"], [
            {"targetPort": 80, "hostPort": 8080, "protocol": "TCP"},
        ])
        self.assertIsNone(converter._volume_policy("isolated", "/data"))
        for name in ("inherited", "unmapped"):
            self.assertEqual(converter._chart_ref(name, "unused"), ChartRef("oci://example.test/shared", "1.0.0"))
            self.assertEqual(converter._volume_policy(name, "/data"), "bind")

    def test_rejects_invalid_inherit_defaults(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "defaults.yaml"
        for name, value in (("api", "false"), ("api", 0), ("api", None), ("_defaults", False)):
            with self.subTest(name=name, value=value):
                chart_map.write_text(yaml.safe_dump({"services": {name: {"inherit_defaults": value}}}))
                with self.assertRaisesRegex(ConversionError, "inherit_defaults"):
                    ComposeToHelmfileConverter(
                        compose_file=root / "compose.yml", profiles=[],
                        output_dir=root / "output", chart_map=chart_map,
                    )

    def test_rejects_invalid_chart_map_defaults(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "defaults.yaml"
        for defaults in ([], {"chart": "example"}, {"values": []}, {"unknown": True},
                         {"ros_params": []}, {"port_policies": {80: "invalid"}},
                         {"volume_policies": {"/data": "invalid"}}):
            with self.subTest(defaults=defaults):
                chart_map.write_text(yaml.safe_dump({"services": {"_defaults": defaults}}))
                with self.assertRaisesRegex(ConversionError, "_defaults"):
                    ComposeToHelmfileConverter(
                        compose_file=root / "compose.yml", profiles=[],
                        output_dir=root / "output", chart_map=chart_map,
                    )

    def test_rejects_invalid_chart_map_service_values(self) -> None:
        self.converter.chart_map["services"]["router"] = {
            "chart": "oci://example.test/zenoh-router",
            "version": "1.0.0",
            "values": {"openadservice": ["gpu"]},
        }
        with (
            patch.object(self.converter, "_chart_defaults", return_value={}),
            self.assertRaisesRegex(ConversionError, "router: chart values openadservice"),
        ):
            self.converter._convert_service("router", {"image": "example.test/router:1"})

    def test_base_chart_takes_values_at_top_level(self) -> None:
        chart = ChartRef("oci://example.test/openadservice", "1.3.2")
        base_values = {"name": None, "gpu": False, "ports": []}

        def fetch(command, **kwargs):
            destination = Path(command[command.index("--destination") + 1])
            with tarfile.open(destination / "openadservice-1.3.2.tgz", "w:gz") as archive:
                for name, content in (
                    ("openadservice/Chart.yaml", "name: openadservice\n"),
                    ("openadservice/values.yaml", yaml.safe_dump(base_values)),
                ):
                    data = content.encode()
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))

        self.converter.chart_map["services"]["talker"] = {
            "chart": chart.url,
            "version": chart.version,
            "values": {"gpu": True},
        }
        with patch("generate_helmfile_from_compose.subprocess.run", side_effect=fetch):
            self.assertEqual(self.converter._chart_defaults(chart), base_values)
            converted = self.converter._convert_service(
                "talker", {"image": "example.test/talker:1"}
            )

        self.assertIs(converted.values["gpu"], True)
        self.assertEqual(converted.parent_values, {})
        values = self.converter._render_values(converted)
        self.assertTrue(values.startswith(
            'namePrefix: {{ env "DEPLOYMENT_PREFIX" | quote }}\n'
            '{{- if env "NODE" }}\n'
            "nodeSelector:\n"
            '  kubernetes.io/hostname: {{ env "NODE" | quote }}\n'
            "{{- end }}\n"
        ))
        self.assertIn("\ngpu: true\n", values)
        self.assertNotIn("openadservice:", values)

    def test_block_indentation_follows_values_root(self) -> None:
        source = self.converter.compose_dir / "params.yml"
        source.write_text("/**:\n  ros__parameters:\n    timeout_s: 1.0\n")
        for chart, indent in (
            (ChartRef("oci://example.test/service", "1.0.0"), 2),
            (ChartRef("oci://example.test/openadservice", "1.3.2"), 0),
        ):
            with self.subTest(chart=chart.url):
                service = ConvertedService(
                    name="service",
                    release_name="service",
                    chart=chart,
                    values_dir="service",
                    values={
                        "args": ["bash", "-c", "echo a\necho b\n"],
                        "volumes": [{"mountPath": "/config.txt", "dataFile": "config.txt"}],
                    },
                    param_source=source,
                    param_filename="params.yml",
                    ros_params={"timeout_s": 5.0},
                )
                values = self.converter._render_values(service)
                pad = " " * indent
                self.assertIn(
                    f"{pad}- |\n{pad}  echo a\n{pad}  echo b\n", values,
                )
                self.assertIn(
                    f'{pad}  data: |\n{{{{ readFile "config.txt" | indent {indent + 4} }}}}\n',
                    values,
                )
                self.assertIn(
                    f"{pad}rosParamFileData: |\n"
                    f'{{{{ readFile "params.yml" | indent {indent + 2} }}}}\n'
                    f"{pad}  /**:\n"
                    f"{pad}    ros__parameters:\n"
                    f"{pad}      timeout_s: 5.0\n",
                    values,
                )

    def test_variable_directory_bind_uses_runtime_host_root(self) -> None:
        root = self.converter.compose_dir
        source_file = root / "openadstack/monitoring/docker-compose.yml"
        source_file.parent.mkdir(parents=True)
        source_file.touch()
        source_dir = root / "openadstack/monitoring/volume"
        source_dir.mkdir()
        self.converter.raw_services["bag-recorder"] = {
            "volumes": [
                "../../${BAG_DIRECTORY:-openadstack/monitoring/volume}:/tmp/rosbags"
            ]
        }
        self.converter.raw_service_sources["bag-recorder"] = source_file
        resolved_service = {
            "image": "example.test/bag:1",
            "volumes": [{
                "type": "bind", "source": str(source_dir), "target": "/tmp/rosbags",
            }],
        }
        with (
            patch.object(
                self.converter, "_chart_ref",
                return_value=ChartRef("oci://example.test/bag", "1.0.0"),
            ),
            patch.object(
                self.converter, "_chart_defaults",
                return_value={"name": "bag-recorder", "image": resolved_service["image"]},
            ),
        ):
            converted = self.converter._convert_service("bag-recorder", resolved_service)

        values = self.converter._render_values(converted)
        self.assertIn("mountPath: /tmp/rosbags", values)
        self.assertIn('env "BAG_DIRECTORY"', values)
        self.assertIn('requiredEnv "PROJECT_PATH"', values)

    def test_fixed_binary_file_is_copied_beside_generated_values(self) -> None:
        root = self.converter.compose_dir
        source = root / "assets/model.bin"
        source.parent.mkdir()
        source.write_bytes(b"\x00\xff" * 10)
        volumes, param_source, param_filename, config_sources, file_sources, directories = (
            self.converter._volumes(
                "binary-service",
                {"volumes": [{
                    "type": "bind", "source": str(source), "target": "/model.bin",
                }]},
                {},
                "assets/binary-service",
            )
        )
        self.assertIsNone(param_source)
        self.assertIsNone(param_filename)
        self.assertFalse(config_sources)
        self.assertEqual(file_sources, {"model.bin": source})
        self.assertFalse(directories)
        self.assertIn('requiredEnv "PROJECT_PATH"', volumes[0]["hostPath"])
        service = ConvertedService(
            name="binary-service",
            release_name="binary-service",
            chart=ChartRef("oci://example.test/binary-service", "1.0.0"),
            values_dir="assets/binary-service",
            values={"volumes": volumes},
            file_sources=file_sources,
        )
        self.converter.compose_file.write_text("services: {}\n", encoding="utf-8")
        self.converter.env_file.write_text("", encoding="utf-8")
        with (
            patch.object(self.converter, "_discover_raw_services", return_value={}),
            patch.object(
                self.converter, "_resolve_compose",
                return_value={"services": {"binary-service": {}}},
            ),
            patch.object(self.converter, "_convert_service", return_value=service),
        ):
            self.converter.convert()

        copied = self.converter.output_dir / "assets/binary-service/model.bin"
        self.assertEqual(copied.read_bytes(), source.read_bytes())

    def test_directory_copy_replaces_stale_generated_files(self) -> None:
        source = self.converter.compose_dir / "assets/objects"
        source.mkdir(parents=True)
        (source / "objects.json").write_text("{}", encoding="utf-8")
        (source / ".gitignore").write_text("*.json\n", encoding="utf-8")
        volumes, _, _, _, files, directories = self.converter._volumes(
            "object-service",
            {"volumes": [{
                "type": "bind", "source": str(source), "target": "/config/objects",
            }]},
            {},
            "assets/object-service",
        )
        self.assertFalse(files)
        self.assertEqual(directories, {"objects": source})
        self.assertIn("assets/object-service/objects", volumes[0]["hostPath"])
        service = ConvertedService(
            name="object-service",
            release_name="object-service",
            chart=ChartRef("oci://example.test/object-service", "1.0.0"),
            values_dir="assets/object-service",
            values={"volumes": volumes},
            directory_sources=directories,
        )
        self.converter.compose_file.write_text("services: {}\n", encoding="utf-8")
        self.converter.env_file.write_text("", encoding="utf-8")
        destination = self.converter.output_dir / "assets/object-service/objects"
        destination.mkdir(parents=True)
        (destination / "stale.json").write_text("old", encoding="utf-8")
        with (
            patch.object(self.converter, "_discover_raw_services", return_value={}),
            patch.object(
                self.converter, "_resolve_compose",
                return_value={"services": {"object-service": {}}},
            ),
            patch.object(self.converter, "_convert_service", return_value=service),
        ):
            self.converter.convert()
        self.assertTrue(
            (self.converter.output_dir / "environments/services.yaml.gotmpl").is_file()
        )
        self.assertFalse(
            (self.converter.output_dir / "environments/overrides.yaml.gotmpl").exists()
        )
        self.assertEqual((destination / "objects.json").read_text(), "{}")
        self.assertFalse((destination / ".gitignore").exists())
        self.assertFalse((destination / "stale.json").exists())

    def test_bind_overrides_directory_copy(self) -> None:
        source = self.converter.compose_dir / "shared"
        source.mkdir()
        chart_map = self.converter.compose_dir / "volume-policies.yaml"
        chart_map.write_text(
            "services:\n  shared-service:\n    volume_policies:\n"
            "      /keep: bind\n      /copied: copy\n"
        )
        self.converter = ComposeToHelmfileConverter(
            compose_file=self.converter.compose_file, profiles=[],
            output_dir=self.converter.output_dir, chart_map=chart_map,
        )
        volumes, _, _, _, _, directories = self.converter._volumes(
            "shared-service",
            {"volumes": [
                {"type": "bind", "source": str(source), "target": "/keep"},
            ]},
            {},
            "assets/shared-service",
        )
        self.assertEqual([volume["mountPath"] for volume in volumes], ["/keep"])
        self.assertIn('requiredEnv "PROJECT_PATH"', volumes[0]["hostPath"])
        self.assertNotIn("assets/shared-service", volumes[0]["hostPath"])
        self.assertFalse(directories)
        for service_name, target in (("other-service", "/keep"), ("shared-service", "/copied")):
            with self.subTest(service=service_name, target=target):
                _, _, _, _, _, directories = self.converter._volumes(
                    service_name,
                    {"volumes": [{"type": "bind", "source": str(source), "target": target}]},
                    {}, "assets/copied-service",
                )
                self.assertEqual(directories, {"shared": source})

    def test_rejects_invalid_service_volume_policies(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "volume-policies.yaml"
        for policies in (None, [], {"relative": "bind"}, {1: "copy"}, {"/keep": "invalid"}, {"/keep": []}):
            with self.subTest(policies=policies):
                chart_map.write_text(yaml.safe_dump({"services": {"api": {"volume_policies": policies}}}))
                with self.assertRaisesRegex(ConversionError, "api: volume_policies"):
                    ComposeToHelmfileConverter(
                        compose_file=root / "compose.yml", profiles=[],
                        output_dir=root / "output", chart_map=chart_map,
                    )

    def test_rejects_legacy_top_level_volume_policies(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "volume-policies.yaml"
        chart_map.write_text("volume_policies:\n  api:\n    /keep: bind\n")
        with self.assertRaisesRegex(ConversionError, "unknown chart map keys: volume_policies"):
            ComposeToHelmfileConverter(
                compose_file=root / "compose.yml", profiles=[],
                output_dir=root / "output", chart_map=chart_map,
            )

    def test_numeric_looking_chart_version_stays_a_string(self) -> None:
        service = ConvertedService(
            name="triton-server",
            release_name="triton-server",
            chart=ChartRef("oci://example.test/triton-server", "26.05"),
            values_dir="openadstack/essentials/triton-server",
        )
        self.assertIn("version: '26.05'", self.converter._render_helmfile([service]))

    @staticmethod
    def _claim(name: str) -> str:
        return f'{{{{ tpl $prefixedName (list (env "DEPLOYMENT_PREFIX") "{name}") | quote }}}}'

    def test_named_volumes_mount_prefixed_claims(self) -> None:
        self.converter.compose_volumes = {
            "app_data": {"name": "project_app_data"},
            "ext": {"name": "pre_existing", "external": True},
            "nfs": {"name": "project_nfs", "driver_opts": {"type": "nfs"}},
        }
        with patch.object(self.converter, "_chart_defaults", return_value={}):
            service = self.converter._convert_service("api", {
                "image": "ghcr.io/example/api:v1.0.0",
                "tmpfs": ["/tmp"],
                "volumes": [
                    {"type": "volume", "source": "app_data", "target": "/data", "volume": {}},
                    {
                        "type": "volume", "source": "app_data", "target": "/logs",
                        "read_only": True, "volume": {"subpath": "logs"},
                    },
                    {"type": "volume", "source": "ext", "target": "/ext", "volume": {}},
                    {"type": "volume", "source": "nfs", "target": "/nfs", "volume": {}},
                    {"type": "volume", "target": "/anonymous", "volume": {}},
                    {"type": "tmpfs", "target": "/scratch"},
                ],
            })

        self.assertEqual(service.values["volumes"], [
            {"mountPath": "/data", "persistentVolumeClaim": self._claim("app-data")},
            {
                "mountPath": "/logs", "persistentVolumeClaim": self._claim("app-data"),
                "persistentVolumeClaimPath": "logs", "readOnly": True,
            },
            # external volumes are neither prefixed nor created
            {"mountPath": "/ext", "persistentVolumeClaim": "pre-existing"},
        ])
        self.assertEqual(service.volume_claims, ("app_data",))
        self.assertTrue(service.uses_name_helper)
        self.assertEqual(service.warnings, [
            "tmpfs /tmp is not converted",
            "volume nfs at /nfs uses a volume driver and is not converted",
            "anonymous volume /anonymous is not converted",
            "tmpfs /scratch is not converted",
        ])
        values = self.converter._render_values(service)
        self.assertTrue(values.startswith('{{- $prefixedName := readFile "../../templates/_helpers.tpl" -}}'))
        self.assertIn(f"persistentVolumeClaim: {self._claim('app-data')}", values)

    def test_rejects_absolute_named_volume_subpath(self) -> None:
        with (
            patch.object(self.converter, "_chart_defaults", return_value={}),
            self.assertRaisesRegex(ConversionError, "api: volume subpath must be relative"),
        ):
            self.converter._convert_service("api", {
                "image": "ghcr.io/example/api:v1.0.0",
                "volumes": [{
                    "type": "volume", "source": "data", "target": "/data",
                    "volume": {"subpath": "../data"},
                }],
            })

    def test_chart_without_pvc_support_leaves_named_volume_unmounted(self) -> None:
        self.converter.chart_pvc_support[("oci://ghcr.io/example/api/helm/api", "1.0.0")] = False
        with patch.object(self.converter, "_chart_defaults", return_value={}):
            service = self.converter._convert_service("api", {
                "image": "ghcr.io/example/api:v1.0.0",
                "volumes": [{"type": "volume", "source": "data", "target": "/data", "volume": {}}],
            })

        self.assertNotIn("volumes", service.values)
        self.assertEqual(service.volume_claims, ())
        self.assertFalse(service.uses_name_helper)
        self.assertEqual(len(service.warnings), 1)
        self.assertIn("cannot mount PersistentVolumeClaims (requires openadservice >= 1.3.2)", service.warnings[0])

    def test_detects_pvc_support_of_bundled_base_chart(self) -> None:
        def add_file(archive, name, content):
            data = content.encode()
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))

        def chart_archive(deployment: str | None, bundled: bool) -> tarfile.TarFile:
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w:gz") as archive:
                add_file(archive, "service/Chart.yaml", yaml.safe_dump({
                    "name": "service", "dependencies": [{"name": "openadservice"}],
                }))
                if bundled:
                    child_data = io.BytesIO()
                    with tarfile.open(fileobj=child_data, mode="w:gz") as child:
                        add_file(child, "openadservice/Chart.yaml", "name: openadservice\n")
                        if deployment is not None:
                            add_file(child, "openadservice/templates/deployment.yaml", deployment)
                    child_bytes = child_data.getvalue()
                    entry = tarfile.TarInfo("service/charts/openadservice-1.3.2.tgz")
                    entry.size = len(child_bytes)
                    archive.addfile(entry, io.BytesIO(child_bytes))
                else:
                    add_file(archive, "service/charts/openadservice/Chart.yaml", "name: openadservice\n")
                    if deployment is not None:
                        add_file(
                            archive, "service/charts/openadservice/templates/deployment.yaml",
                            deployment,
                        )
            data.seek(0)
            return tarfile.open(fileobj=data, mode="r:gz")

        for deployment, expected in (
            ("persistentVolumeClaim:\n  claimName: x\n", True),
            ("hostPath:\n  path: /x\n", False),
            (None, None),
        ):
            for bundled in (False, True):
                with self.subTest(expected=expected, bundled=bundled):
                    with chart_archive(deployment, bundled) as archive:
                        self.assertIs(
                            ComposeToHelmfileConverter._supports_pvc_volumes(archive, "service"),
                            expected,
                        )

    def test_shared_named_volume_creates_one_claim_release(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "volumes-chart-map.yaml"
        chart_map.write_text(yaml.safe_dump({
            "services": {"worker": {"values": {"openadservice": {"volumes": [
                {"mountPath": "/replaced", "hostPath": "/srv/replaced"},
            ]}}}},
            "volumes": {
                "_defaults": {"storage_class": "local-path"},
                "db_data": {"size": "20Gi", "access_mode": "ReadWriteOncePod"},
            },
        }))
        converter = ComposeToHelmfileConverter(
            compose_file=root / "compose.yml", profiles=[],
            output_dir=root / "output", env_file=root / ".env", chart_map=chart_map,
        )
        converter.compose_file.write_text("services: {}\n", encoding="utf-8")
        converter.env_file.write_text("", encoding="utf-8")
        services = {
            "db": {
                "image": "ghcr.io/example/db:v1.0.0",
                "volumes": [
                    {"type": "volume", "source": "db_data", "target": "/data", "volume": {}},
                    {"type": "volume", "source": "shared", "target": "/shared", "volume": {}},
                ],
            },
            "worker": {
                "image": "ghcr.io/example/worker:v1.0.0",
                "volumes": [
                    {"type": "volume", "source": "shared", "target": "/shared", "volume": {}},
                    {"type": "volume", "source": "unused", "target": "/replaced", "volume": {}},
                ],
            },
        }
        with (
            patch.object(converter, "_discover_raw_services", return_value={
                "db": {}, "worker": {"profiles": ["eval"]},
            }),
            patch.object(converter, "_resolve_compose", return_value={
                "services": services,
                "volumes": {name: {"name": f"project_{name}"} for name in ("db_data", "shared", "unused")},
            }),
            patch.object(converter, "_chart_defaults", return_value={}),
            patch("builtins.print"),
        ):
            converter.convert()

        output = converter.output_dir
        helmfile = (output / "helmfile.yaml").read_text()
        self.assertIn(
            "\n# Compose named volumes\n"
            "- name: '{{ printf \"%s-volumes\" (env \"DEPLOYMENT_PREFIX\") | trimPrefix \"-\" }}'\n"
            "  chart: ./volumes/chart\n"
            "  values: [volumes/values.yaml.gotmpl]\n",
            helmfile,
        )
        self.assertLess(helmfile.index("# Compose named volumes"), helmfile.index("# db"))
        self.assertEqual(
            (output / "volumes/values.yaml.gotmpl").read_text(),
            '{{- $prefixedName := readFile "../templates/_helpers.tpl" -}}\n'
            "# create a claim while any service mounting it is enabled.\n"
            "persistentVolumeClaims:\n"
            f"  - name: {self._claim('db-data')}\n"
            '    enabled: {{ or (index .Values.serviceEnabled "db" "enabled") }}\n'
            "    size: 20Gi\n"
            "    accessMode: ReadWriteOncePod\n"
            "    storageClassName: local-path\n"
            f"  - name: {self._claim('shared')}\n"
            '    enabled: {{ or (index .Values.serviceEnabled "db" "enabled") '
            '(index .Values.serviceEnabled "worker" "enabled") }}\n'
            "    size: 10Gi\n"
            "    accessMode: ReadWriteOnce\n"
            "    storageClassName: local-path\n",
        )
        for path in ("Chart.yaml", "values.yaml", "templates/persistentvolumeclaims.yaml"):
            self.assertTrue((output / "volumes/chart" / path).is_file(), path)
        self.assertTrue((output / "templates/_helpers.tpl").is_file())
        worker = (output / "other/worker/values.yaml.gotmpl").read_text()
        self.assertIn("hostPath: /srv/replaced", worker)
        self.assertNotIn('"unused"', worker)

    def test_without_named_volumes_no_claim_release_is_generated(self) -> None:
        service = ConvertedService(
            name="api", release_name="api",
            chart=ChartRef("oci://example.test/api", "1.0.0"), values_dir="api",
        )
        self.assertEqual(self.converter._volume_claims([service]), [])
        self.assertNotIn("volumes", self.converter._render_helmfile([service], []))

    def test_volume_claims_reject_name_collisions(self) -> None:
        def service(release_name: str, values_dir: str, claims: tuple[str, ...]) -> ConvertedService:
            return ConvertedService(
                name=release_name, release_name=release_name,
                chart=ChartRef("oci://example.test/api", "1.0.0"),
                values_dir=values_dir, volume_claims=claims,
            )

        for services, message in (
            ([service("a", "a", ("data_dir",)), service("b", "b", ("data-dir",))],
             "data-dir and data_dir produce the same claim name data-dir"),
            ([service("volumes", "volumes", ("data",))], "reserved for Compose volumes"),
            ([service("api", "volumes/api", ("data",))], "reserved for Compose volumes"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(ConversionError, message):
                    self.converter._volume_claims(services)

    def test_rejects_invalid_volume_settings(self) -> None:
        root = Path(self.temp_dir.name)
        chart_map = root / "volume-settings.yaml"
        for volumes, message in (
            ([], "volumes must be a mapping"),
            ({"data": None}, "volumes.data: settings must be a mapping"),
            ({"data": {"policy": "keep"}}, "volumes.data: unknown keys: policy"),
            ({"data": {"size": 10}}, "volumes.data: size must be a storage quantity"),
            ({"data": {"size": "10 GB"}}, "volumes.data: size must be a storage quantity"),
            ({"_defaults": {"storage_class": ""}}, "volumes._defaults: storage_class must be a name"),
            ({"data": {"access_mode": "RWO"}}, "volumes.data: access_mode must be one of"),
        ):
            with self.subTest(volumes=volumes):
                chart_map.write_text(yaml.safe_dump({"volumes": volumes}))
                with self.assertRaisesRegex(ConversionError, message):
                    ComposeToHelmfileConverter(
                        compose_file=root / "compose.yml", profiles=[],
                        output_dir=root / "output", chart_map=chart_map,
                    )


if __name__ == "__main__":
    unittest.main()
