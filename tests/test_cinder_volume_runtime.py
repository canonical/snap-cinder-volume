# SPDX-FileCopyrightText: 2025 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import os
import stat
from pathlib import Path
from unittest.mock import Mock, patch

import jinja2
import pydantic
import pytest
from snaphelpers import SnapCtlError

from cinder_volume import cinder_volume, context, error, services, template


def _get_section(rendered: str, section: str) -> str:
    """Extract the content of a named INI section from a rendered config string."""
    start = rendered.index(f"\n[{section}]\n") + len(f"\n[{section}]\n")
    next_section = rendered.find("\n[", start)
    return rendered[start:next_section] if next_section != -1 else rendered[start:]


class TestGenericCinderVolume:
    """Runtime-oriented tests for GenericCinderVolume."""

    def test_template_files_include_receive_ca_bundle(self):
        """The main CA bundle should be managed as a rendered template."""
        service = cinder_volume.GenericCinderVolume()

        template_files = service.template_files()

        assert any(
            tpl.filename == "receive-ca-bundle.pem"
            and tpl.dest == Path("etc/ssl/certs")
            and tpl.template_name == "receive-ca-bundle.pem.j2"
            for tpl in template_files
        )

    def test_start_services_restarts_on_restart_trigger_file(self):
        """A changed CA bundle should restart the cinder-volume service."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap_service = Mock()
        snap.services.list.return_value = {"cinder-volume": snap_service}
        modified = [
            template.CommonTemplate(
                "receive-ca-bundle.pem",
                Path("etc/ssl/certs"),
                template_name="receive-ca-bundle.pem.j2",
            )
        ]

        service.start_services(snap, modified, [])

        snap_service.restart.assert_called_once_with()
        snap_service.start.assert_not_called()

    def test_backend_contexts_discovers_infinidat_backend(self):
        """Configured Infinidat backends should be loaded at runtime."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.config.get_options.return_value.as_dict.return_value = {
            "database": {"url": "sqlite:///test.db"},
            "rabbitmq": {"url": "amqp://localhost"},
            "cinder": {"project-id": "project-id", "user-id": "user-id"},
            "infinidat": {
                "infinibox01": {
                    "volume-backend-name": "infinibox01",
                    "san-ip": "10.0.0.100",
                    "san-login": "admin",
                    "san-password": "secret",
                    "infinidat-pool-name": "cinder-pool",
                    "protocol": "fc",
                }
            },
        }

        backend_contexts = service.backend_contexts(snap)

        assert list(backend_contexts.contexts) == ["infinibox01"]
        assert isinstance(
            backend_contexts.contexts["infinibox01"], context.InfinidatBackendContext
        )
        assert backend_contexts.context()["cluster_ok"] is False

    def test_backend_contexts_discovers_netapp_backend(self):
        """Configured NetApp backends should be loaded at runtime."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.config.get_options.return_value.as_dict.return_value = {
            "database": {"url": "sqlite:///test.db"},
            "rabbitmq": {"url": "amqp://localhost"},
            "cinder": {"project-id": "project-id", "user-id": "user-id"},
            "netapp": {
                "ontap01": {
                    "volume-backend-name": "ontap01",
                    "netapp-ca-certificate-file": "CA_CONTENT",
                    "protocol": "iscsi",
                }
            },
        }

        backend_contexts = service.backend_contexts(snap)

        assert list(backend_contexts.contexts) == ["ontap01"]
        assert isinstance(
            backend_contexts.contexts["ontap01"], context.NetappBackendContext
        )

    def test_backend_contexts_discovers_nimble_backend(self):
        """Configured Nimble backends should reach the runtime context."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.config.get_options.return_value.as_dict.return_value = {
            "database": {"url": "sqlite:///test.db"},
            "rabbitmq": {"url": "amqp://localhost"},
            "cinder": {"project-id": "project-id", "user-id": "user-id"},
            "nimble": {
                "nimble01": {
                    "volume-backend-name": "nimble01",
                    "san-ip": "10.0.0.1",
                    "san-login": "user",
                    "san-password": "password",
                    "protocol": "iscsi",
                    "nimble-verify-cert-path": "NIMBLE_CA",
                    "nimble-verify-certificate": False,
                }
            },
        }

        backend_contexts = service.backend_contexts(snap)

        assert list(backend_contexts.contexts) == ["nimble01"]
        backend = backend_contexts.contexts["nimble01"]
        assert isinstance(backend, context.NimbleBackendContext)
        assert isinstance(
            backend.backend_config["nimble_verify_cert_path"],
            pydantic.SecretStr,
        )

    def test_backend_contexts_discovers_dellpowervault_backend(self):
        """Configured Dell PowerVault backends should reach the runtime context."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.config.get_options.return_value.as_dict.return_value = {
            "database": {"url": "sqlite:///test.db"},
            "rabbitmq": {"url": "amqp://localhost"},
            "cinder": {"project-id": "project-id", "user-id": "user-id"},
            "dellpowervault": {
                "vault01": {
                    "volume-backend-name": "vault01",
                    "protocol": "iscsi",
                    "driver-ssl-cert": "POWERVAULT_CA",
                }
            },
        }

        backend_contexts = service.backend_contexts(snap)

        assert list(backend_contexts.contexts) == ["vault01"]
        backend = backend_contexts.contexts["vault01"]
        assert isinstance(backend, context.DellpowervaultBackendContext)
        assert isinstance(backend.backend_config["driver_ssl_cert"], pydantic.SecretStr)

    def test_netapp_tls_material_renders_secure_files_and_paths(self, tmp_path):
        """NetApp TLS content should be written exactly outside Jinja."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        values = {
            "netapp_ssl_cert_path": "TRANSPORT{{ snap_paths.common }}",
            "netapp_private_key_file": "PRIVATE{% if unsafe %}KEY{% endif %}",
            "netapp_certificate_file": "CLIENT_CERT_CONTENT\n",
            "netapp_ca_certificate_file": "CLIENT_CA_CONTENT",
        }
        backend = context.NetappBackendContext(
            "ontap01",
            {
                "volume_backend_name": "ontap01",
                **values,
                "netapp_private_key_file": pydantic.SecretStr(
                    values["netapp_private_key_file"]
                ),
                "netapp_certificate_host_validation": False,
            },
        )
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )
        env.globals.update(
            {
                "backend_ctx": context.backend_ctx,
                "cinder_name": context.cinder_name,
                "cinder_ctx": context.cinder_ctx,
            }
        )
        render_context = {
            "snap_paths": {"common": tmp_path},
            "cinder_backends": {"contexts": {"ontap01": backend.cinder_context()}},
            context.BACKEND_CTX_KEY: backend.context(),
            context.CINDER_CTX_KEY: "ontap01",
        }
        render_context["cinder_backends"]["contexts"]["ontap01"] = (
            service._render_specific_backend_configs(
                render_context, backend.cinder_context()
            )
        )

        for tpl in backend.template_files():
            service._process_template(snap, env, tpl, render_context)
        for material in backend.tls_materials:
            service._process_backend_tls_material(snap, backend, material)

        backend_dir = tmp_path / "etc/cinder/cinder.conf.d"
        rendered_config = (backend_dir / "ontap01.conf").read_text()
        expected = {
            "ontap01-netapp-ssl-cert.pem": (
                values["netapp_ssl_cert_path"].encode(),
                0o640,
            ),
            "ontap01-netapp-private-key.pem": (
                values["netapp_private_key_file"].encode(),
                0o600,
            ),
            "ontap01-netapp-certificate.pem": (
                values["netapp_certificate_file"].encode(),
                0o640,
            ),
            "ontap01-netapp-ca-certificate.pem": (
                values["netapp_ca_certificate_file"].encode(),
                0o640,
            ),
        }
        for filename, (content, mode) in expected.items():
            material_file = backend_dir / filename
            assert material_file.read_bytes() == content
            assert material_file.stat().st_mode & 0o777 == mode
            assert str(material_file) in rendered_config
            assert content.decode().strip() not in rendered_config
        assert "netapp_certificate_host_validation = False" in rendered_config

    def test_nimble_tls_material_renders_secure_file_and_path(self, tmp_path, caplog):
        """Nimble CA content should stay opaque and out of config and logs."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        material_value = "NIMBLE{{ unsafe }}"
        backend = context.NimbleBackendContext(
            "nimble01",
            {
                "volume_backend_name": "nimble01",
                "nimble_verify_cert_path": pydantic.SecretStr(material_value),
                "nimble_verify_certificate": False,
            },
        )
        backends = context.CinderBackendContexts(["nimble01"], {"nimble01": backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(return_value=[])

        service.template(snap)

        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        material_file = backend_dir / "nimble01-nimble-verify-cert.pem"
        rendered_config = (backend_dir / "nimble01.conf").read_text()
        assert material_file.read_text() == material_value
        assert material_file.stat().st_mode & 0o777 == 0o640
        assert f"nimble_verify_cert_path = {material_file}" in rendered_config
        assert "nimble_verify_certificate = False" in rendered_config
        assert material_value not in rendered_config
        assert material_value not in caplog.text

    def test_removing_nimble_tls_option_removes_material_file(self, tmp_path):
        """Removing Nimble CA content should remove its managed file."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.NimbleBackendContext("nimble01", {})
        material = next(
            item
            for item in backend.tls_materials
            if item.content_option == "nimble_verify_cert_path"
        )
        material_file = tmp_path / material.output_path()
        material_file.parent.mkdir(parents=True)
        material_file.write_text("OLD_NIMBLE_CA")

        changed = service._process_backend_tls_material(snap, backend, material)

        assert changed is True
        assert not material_file.exists()

    def test_pure_replication_tls_renders_file_and_device_path(self, tmp_path, caplog):
        """The replication CA is written to a file referenced by replication_device."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        material_value = "REPL_CA{{ unsafe }}"
        device = "backend_id:target,san_ip:192.0.2.1,api_token:TOKEN,type:sync"
        backend = context.PureBackendContext(
            "pure01",
            {
                "volume_backend_name": "pure01",
                "replication_device": device,
                "replication_driver_ssl_cert": pydantic.SecretStr(material_value),
            },
        )
        backends = context.CinderBackendContexts(["pure01"], {"pure01": backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(return_value=[])

        service.template(snap)

        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        material_file = backend_dir / "pure01.replication.pem"
        rendered_config = (backend_dir / "pure01.conf").read_text()
        assert material_file.read_text() == material_value
        assert material_file.stat().st_mode & 0o777 == 0o640
        assert (
            f"replication_device = {device},"
            f"ssl_cert_verify:true,ssl_cert_path:{material_file}"
        ) in rendered_config
        assert "{{ snap_paths.common }}" not in rendered_config
        assert "replication_driver_ssl_cert" not in rendered_config
        assert material_value not in rendered_config
        assert material_value not in caplog.text

    def test_removing_pure_replication_tls_option_removes_file(self, tmp_path):
        """Unsetting the replication CA removes its file and the device suffix."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        device = "backend_id:target,san_ip:192.0.2.1,api_token:TOKEN,type:sync"
        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        material_file = backend_dir / "pure01.replication.pem"
        backend_dir.mkdir(parents=True)
        material_file.write_text("OLD_REPL_CA")
        backend = context.PureBackendContext(
            "pure01",
            {"volume_backend_name": "pure01", "replication_device": device},
        )
        backends = context.CinderBackendContexts(["pure01"], {"pure01": backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(return_value=[])

        service.template(snap)

        rendered_config = (backend_dir / "pure01.conf").read_text()
        assert not material_file.exists()
        assert f"replication_device = {device}\n" in rendered_config
        assert "ssl_cert" not in rendered_config

    def test_replication_cert_cleanup_keeps_similarly_named_primary_cert(
        self, tmp_path
    ):
        """Pruning replication certs must not delete another backend's cert."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        name = "foo_replication"
        backend = context.PureBackendContext(
            name,
            {
                "volume_backend_name": name,
                "driver_ssl_cert": pydantic.SecretStr("PRIMARY_CA"),
            },
        )
        backends = context.CinderBackendContexts([name], {name: backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(return_value=[])
        service.setup_dirs = Mock()
        service.start_services = Mock()

        service.configure(snap)

        primary = tmp_path / context.ETC_CINDER_D_CONF_DIR / f"{name}.pem"
        assert primary.read_text() == "PRIMARY_CA"

    def test_removing_netapp_tls_option_removes_material_file(self, tmp_path):
        """Removing one NetApp TLS value should unlink its managed file."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        material_file = (
            tmp_path / "etc/cinder/cinder.conf.d/ontap01-netapp-private-key.pem"
        )
        material_file.parent.mkdir(parents=True)
        material_file.write_text("OLD_PRIVATE_KEY\n")
        backend = context.NetappBackendContext(
            "ontap01", {"volume_backend_name": "ontap01"}
        )
        material = next(
            item
            for item in backend.tls_materials
            if item.filename == "ontap01-netapp-private-key.pem"
        )

        changed = service._process_backend_tls_material(snap, backend, material)

        assert changed is True
        assert not material_file.exists()

    @pytest.mark.parametrize(
        ("backend", "option", "filename", "verify_option"),
        [
            (
                context.BaseBackendContext(
                    "generic01", {"driver_ssl_cert": "GENERIC{{ value }}"}
                ),
                "driver_ssl_cert",
                "generic01.pem",
                "driver_ssl_cert_verify",
            ),
            (
                context.HitachiBackendContext(
                    "hitachi01",
                    {
                        "hitachi_mirror_ssl_cert": pydantic.SecretStr(
                            "MIRROR{% value %}"
                        )
                    },
                ),
                "hitachi_mirror_ssl_cert",
                "hitachi01_mirror.pem",
                "hitachi_mirror_ssl_cert_verify",
            ),
        ],
    )
    def test_generic_tls_materials_use_direct_writer(
        self, tmp_path, backend, option, filename, verify_option
    ):
        """Generic and Hitachi TLS values should use the shared raw writer."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        material = next(
            item for item in backend.tls_materials if item.content_option == option
        )

        changed = service._process_backend_tls_material(snap, backend, material)

        output = tmp_path / context.ETC_CINDER_D_CONF_DIR / filename
        assert changed is True
        value = backend.backend_config[option]
        if isinstance(value, pydantic.SecretStr):
            value = value.get_secret_value()
        assert output.read_text() == value
        assert output.stat().st_mode & 0o777 == 0o640
        assert backend.cinder_context()[verify_option] is True

    def test_hitachi_mirror_material_is_opaque_and_path_only(self, tmp_path, caplog):
        """Hitachi mirror PEM should stay opaque and out of config and logs."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        material_value = "MIRROR{% unsafe %}"
        backend = context.HitachiBackendContext(
            "hitachi01",
            {
                "volume_backend_name": "hitachi01",
                "hitachi_mirror_ssl_cert": pydantic.SecretStr(material_value),
            },
        )
        backends = context.CinderBackendContexts(["hitachi01"], {"hitachi01": backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(return_value=[])

        service.template(snap)

        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        material_file = backend_dir / "hitachi01_mirror.pem"
        rendered_config = (backend_dir / "hitachi01.conf").read_text()
        assert material_file.read_text() == material_value
        assert material_file.stat().st_mode & 0o777 == 0o640
        assert f"hitachi_mirror_ssl_cert_path = {material_file}" in rendered_config
        assert "hitachi_mirror_ssl_cert_verify = True" in rendered_config
        assert "hitachi_mirror_ssl_cert =" not in rendered_config
        assert material_value not in rendered_config
        assert material_value not in caplog.text

    def test_direct_writer_replaces_from_restrictive_same_directory_temp(
        self, tmp_path
    ):
        """A changed material should be replaced from a restrictive peer file."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.BaseBackendContext(
            "generic01", {"driver_ssl_cert": "EXACT\n{{ jinja }}"}
        )
        material = next(iter(backend.tls_materials))

        with (
            patch("os.fchmod", wraps=os.fchmod) as fchmod,
            patch("os.replace", wraps=os.replace) as replace,
        ):
            changed = service._process_backend_tls_material(snap, backend, material)

        source, destination = replace.call_args.args
        assert changed is True
        assert Path(source).parent == Path(destination).parent
        assert Path(source) != Path(destination)
        assert [item.args[1] for item in fchmod.call_args_list] == [0o600, 0o640]
        assert Path(destination).read_bytes() == b"EXACT\n{{ jinja }}"

    def test_template_writer_replaces_from_same_directory_temp(self, tmp_path):
        """Rendered configuration should use the shared atomic writer."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        env = jinja2.Environment(loader=jinja2.DictLoader({"backend.j2": "NEW"}))
        tpl = template.CommonTemplate(
            "backend.conf",
            context.ETC_CINDER_D_CONF_DIR,
            template_name="backend.j2",
        )

        with patch("os.replace", wraps=os.replace) as replace:
            changed = service._process_template(snap, env, tpl, {})

        source, destination = replace.call_args.args
        assert changed is True
        assert Path(source).parent == Path(destination).parent
        assert Path(destination).read_bytes() == b"NEW\n"

    def test_direct_writer_skips_identical_content_and_mode(self, tmp_path):
        """An exact existing material should not be replaced."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.BaseBackendContext(
            "generic01", {"driver_ssl_cert": "UNCHANGED"}
        )
        material = next(iter(backend.tls_materials))
        output = tmp_path / material.output_path()
        output.parent.mkdir(parents=True)
        output.write_bytes(b"UNCHANGED")
        output.chmod(0o640)

        with patch("os.replace", wraps=os.replace) as replace:
            changed = service._process_backend_tls_material(snap, backend, material)

        assert changed is False
        replace.assert_not_called()

    def test_direct_writer_replaces_content_with_wrong_mode(self, tmp_path):
        """A material with the wrong mode should be atomically replaced."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.BaseBackendContext(
            "generic01", {"driver_ssl_cert": "UNCHANGED"}
        )
        material = next(iter(backend.tls_materials))
        output = tmp_path / material.output_path()
        output.parent.mkdir(parents=True)
        output.write_bytes(b"UNCHANGED")
        output.chmod(0o600)

        with patch("os.replace", wraps=os.replace) as replace:
            changed = service._process_backend_tls_material(snap, backend, material)

        assert changed is True
        replace.assert_called_once()
        assert output.stat().st_mode & 0o777 == 0o640

    def test_direct_writer_replaces_symlink_instead_of_following_it(self, tmp_path):
        """An existing symlink must not satisfy the unchanged-file check."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.BaseBackendContext("generic01", {"driver_ssl_cert": "SAME"})
        material = next(iter(backend.tls_materials))
        target = tmp_path / "operator-owned.pem"
        target.write_bytes(b"SAME")
        target.chmod(0o640)
        output = tmp_path / material.output_path()
        output.parent.mkdir(parents=True)
        output.symlink_to(target)

        changed = service._process_backend_tls_material(snap, backend, material)

        assert changed is True
        assert not output.is_symlink()
        assert output.read_bytes() == b"SAME"
        assert target.read_bytes() == b"SAME"

    def test_direct_writer_cleans_temporary_file_after_replace_failure(self, tmp_path):
        """A failed replacement should not leave raw temporary material behind."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.BaseBackendContext(
            "generic01", {"driver_ssl_cert": "SENSITIVE"}
        )
        material = next(iter(backend.tls_materials))
        output_dir = tmp_path / material.dest

        with (
            patch("os.replace", side_effect=OSError("replace failed")),
            pytest.raises(OSError, match="replace failed"),
        ):
            service._process_backend_tls_material(snap, backend, material)

        assert list(output_dir.iterdir()) == []

    def test_direct_writer_rejects_material_path_outside_destination(self, tmp_path):
        """A backend name must not redirect TLS material outside its directory."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.BaseBackendContext(
            "../escape", {"driver_ssl_cert": "SENSITIVE"}
        )
        material = next(iter(backend.tls_materials))

        with pytest.raises(ValueError, match="outside its destination"):
            service._process_backend_tls_material(snap, backend, material)

        assert not (tmp_path / "etc/cinder/escape.pem").exists()

    def test_template_dispatches_tls_material_to_direct_writer(self, tmp_path):
        """The rendering lifecycle should process TLS descriptors directly."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend = context.BaseBackendContext(
            "generic01", {"driver_ssl_cert": "OPAQUE{{ snap_paths.common }}"}
        )
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(return_value=[])
        backend.template_files = Mock(return_value=[])

        modified = service.template(snap)

        material = next(iter(backend.tls_materials))
        assert modified == [material]
        assert (tmp_path / material.output_path()).read_text() == (
            "OPAQUE{{ snap_paths.common }}"
        )

    def test_generic_tls_material_is_opaque_and_path_only(self, tmp_path, caplog):
        """Generic backend PEM should stay opaque and out of config and logs."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        material_value = "GENERIC{{ unsafe }}"
        backend = context.BaseBackendContext(
            "generic01",
            {
                "volume_backend_name": "generic01",
                "driver_ssl_cert": pydantic.SecretStr(material_value),
            },
        )
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(return_value=[])

        service.template(snap)

        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        material_file = backend_dir / "generic01.pem"
        rendered_config = (backend_dir / "generic01.conf").read_text()
        assert material_file.read_text() == material_value
        assert material_file.stat().st_mode & 0o777 == 0o640
        assert f"driver_ssl_cert_path = {material_file}" in rendered_config
        assert "driver_ssl_cert_verify = True" in rendered_config
        assert "driver_ssl_cert =" not in rendered_config
        assert material_value not in rendered_config
        assert material_value not in caplog.text

    def test_template_render_failure_preserves_previously_rendered_file(self, tmp_path):
        """All templates must render successfully before any file is replaced."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        templates_dir = tmp_path / "templates"
        templates_dir.mkdir()
        (templates_dir / "valid.j2").write_text("NEW_CONTENT")
        output = tmp_path / context.ETC_CINDER_D_CONF_DIR / "valid.conf"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"ACTIVE_CONTENT\n")
        backend = context.BaseBackendContext("generic01", {})
        backend.template_files = Mock(return_value=[])
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        service.backend_contexts = Mock(return_value=backends)
        service.template_files = Mock(
            return_value=[
                template.CommonTemplate(
                    "valid.conf",
                    context.ETC_CINDER_D_CONF_DIR,
                    template_name="valid.j2",
                ),
                template.CommonTemplate(
                    "missing.conf",
                    context.ETC_CINDER_D_CONF_DIR,
                    template_name="missing.j2",
                ),
            ]
        )

        with pytest.raises(error.CinderError, match="prepare configuration files"):
            service.template(snap)

        assert output.read_bytes() == b"ACTIVE_CONTENT\n"

    def test_prepared_files_reject_duplicate_destinations_before_writing(
        self, tmp_path
    ):
        """Two descriptors must not manage the same resolved destination."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        first = template.CommonTemplate("duplicate.conf", context.ETC_CINDER_D_CONF_DIR)
        second = template.CommonTemplate(
            "duplicate.conf", context.ETC_CINDER_D_CONF_DIR
        )
        output = tmp_path / first.output_path()
        output.parent.mkdir(parents=True)
        output.write_bytes(b"ACTIVE\n")

        with pytest.raises(error.CinderError, match="duplicate managed destination"):
            service._write_prepared_files(
                snap, [(first, b"FIRST\n"), (second, b"SECOND\n")]
            )

        assert output.read_bytes() == b"ACTIVE\n"

    def test_configure_rejects_duplicate_destinations_before_setup(self, tmp_path):
        """Destination ownership must be unique before directory mutation."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        templates_dir = tmp_path / "templates"
        templates_dir.mkdir()
        (templates_dir / "duplicate.j2").write_text("CONTENT")
        duplicate = template.CommonTemplate(
            "duplicate.conf",
            context.ETC_CINDER_D_CONF_DIR,
            template_name="duplicate.j2",
        )
        service.template_files = Mock(return_value=[duplicate, duplicate])
        service.render_context = Mock(return_value={"snap_paths": {"common": tmp_path}})
        backend = context.BaseBackendContext("generic01", {})
        backend.template_files = Mock(return_value=[])
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.backend_contexts = Mock(return_value=backends)
        service.setup_dirs = Mock()

        with pytest.raises(error.CinderError, match="prepare configuration files"):
            service.configure(snap)

        service.setup_dirs.assert_not_called()
        assert not (tmp_path / duplicate.output_path()).exists()

    def test_prepared_files_roll_back_after_later_replace_failure(self, tmp_path):
        """A failed later replacement must restore earlier active files."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        first = template.CommonTemplate("first.conf", context.ETC_CINDER_D_CONF_DIR)
        second = template.CommonTemplate("second.conf", context.ETC_CINDER_D_CONF_DIR)
        first_output = tmp_path / first.output_path()
        second_output = tmp_path / second.output_path()
        first_output.parent.mkdir(parents=True)
        first_output.write_bytes(b"ACTIVE_FIRST\n")
        second_output.write_bytes(b"ACTIVE_SECOND\n")
        real_replace = os.replace
        replacements = 0

        def fail_second_replace(source, destination):
            nonlocal replacements
            if Path(destination) in {first_output, second_output}:
                replacements += 1
            if replacements == 2:
                raise OSError("replace failed")
            return real_replace(source, destination)

        with (
            patch("os.replace", side_effect=fail_second_replace),
            pytest.raises(OSError, match="replace failed"),
        ):
            service._write_prepared_files(
                snap, [(first, b"NEW_FIRST\n"), (second, b"NEW_SECOND\n")]
            )

        assert first_output.read_bytes() == b"ACTIVE_FIRST\n"
        assert second_output.read_bytes() == b"ACTIVE_SECOND\n"
        assert list(first_output.parent.glob(".*")) == []

    def test_prepared_files_replace_before_deleting(self, tmp_path):
        """All replacements must finish before requested deletions begin."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        removed = template.CommonTemplate("removed.conf", context.ETC_CINDER_D_CONF_DIR)
        replaced = template.CommonTemplate(
            "replaced.conf", context.ETC_CINDER_D_CONF_DIR
        )
        removed_output = tmp_path / removed.output_path()
        replaced_output = tmp_path / replaced.output_path()
        removed_output.parent.mkdir(parents=True)
        removed_output.write_bytes(b"REMOVE\n")
        replaced_output.write_bytes(b"ACTIVE\n")
        real_replace = os.replace
        real_unlink = Path.unlink
        operations = []

        def observe_replace(source, destination):
            if Path(destination) == replaced_output:
                operations.append("replace")
            return real_replace(source, destination)

        def observe_unlink(path, *args, **kwargs):
            if path == removed_output:
                operations.append("delete")
            return real_unlink(path, *args, **kwargs)

        with (
            patch("os.replace", side_effect=observe_replace),
            patch.object(Path, "unlink", autospec=True, side_effect=observe_unlink),
        ):
            service._write_prepared_files(snap, [(removed, None), (replaced, b"NEW\n")])

        assert operations == ["replace", "delete"]

    def test_prepared_files_roll_back_after_later_delete_failure(self, tmp_path):
        """A failed deletion must restore replacements and earlier deletions."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        replaced = template.CommonTemplate(
            "replaced.conf", context.ETC_CINDER_D_CONF_DIR
        )
        first_removed = template.CommonTemplate(
            "first-removed.conf", context.ETC_CINDER_D_CONF_DIR
        )
        second_removed = template.CommonTemplate(
            "second-removed.conf", context.ETC_CINDER_D_CONF_DIR
        )
        outputs = {
            replaced: tmp_path / replaced.output_path(),
            first_removed: tmp_path / first_removed.output_path(),
            second_removed: tmp_path / second_removed.output_path(),
        }
        outputs[replaced].parent.mkdir(parents=True)
        for managed_file, output in outputs.items():
            output.write_bytes(f"ACTIVE_{managed_file.filename}\n".encode())
        real_unlink = Path.unlink

        def fail_second_delete(path, *args, **kwargs):
            if path == outputs[second_removed]:
                raise PermissionError("delete failed")
            return real_unlink(path, *args, **kwargs)

        with (
            patch.object(Path, "unlink", autospec=True, side_effect=fail_second_delete),
            pytest.raises(PermissionError, match="delete failed"),
        ):
            service._write_prepared_files(
                snap,
                [(replaced, b"NEW\n"), (first_removed, None), (second_removed, None)],
            )

        for managed_file, output in outputs.items():
            assert output.read_bytes() == (f"ACTIVE_{managed_file.filename}\n".encode())
        assert list(outputs[replaced].parent.glob(".*")) == []

    def test_prepared_files_restore_symlink_after_later_failure(self, tmp_path):
        """Rollback must restore a symlink without modifying its target."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        symlink_file = template.CommonTemplate(
            "linked.conf", context.ETC_CINDER_D_CONF_DIR
        )
        later_file = template.CommonTemplate(
            "later.conf", context.ETC_CINDER_D_CONF_DIR
        )
        symlink_output = tmp_path / symlink_file.output_path()
        later_output = tmp_path / later_file.output_path()
        symlink_output.parent.mkdir(parents=True)
        target = tmp_path / "operator-owned.conf"
        target.write_bytes(b"OPERATOR\n")
        symlink_output.symlink_to(target)
        later_output.write_bytes(b"ACTIVE_LATER\n")
        real_replace = os.replace

        def fail_later_replace(source, destination):
            if Path(destination) == later_output:
                raise OSError("replace failed")
            return real_replace(source, destination)

        with (
            patch("os.replace", side_effect=fail_later_replace),
            pytest.raises(OSError, match="replace failed"),
        ):
            service._write_prepared_files(
                snap, [(symlink_file, b"NEW\n"), (later_file, b"NEW_LATER\n")]
            )

        assert symlink_output.is_symlink()
        assert symlink_output.resolve() == target
        assert target.read_bytes() == b"OPERATOR\n"
        assert later_output.read_bytes() == b"ACTIVE_LATER\n"
        assert list(symlink_output.parent.glob(".*")) == []

    def test_prepared_replacements_keep_active_paths_present(self, tmp_path):
        """Replacing files must never rename active paths out of the way."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        managed_file = template.CommonTemplate(
            "active.conf", context.ETC_CINDER_D_CONF_DIR
        )
        output = tmp_path / managed_file.output_path()
        output.parent.mkdir(parents=True)
        output.write_bytes(b"ACTIVE\n")
        real_replace = os.replace
        active_path_states = []

        def observe_replace(source, destination):
            if Path(destination) == output:
                active_path_states.append(output.exists())
            return real_replace(source, destination)

        with patch("os.replace", side_effect=observe_replace):
            service._write_prepared_files(snap, [(managed_file, b"NEW\n")])

        assert active_path_states == [True]
        assert output.read_bytes() == b"NEW\n"

    def test_removing_netapp_backend_removes_owned_material_only(self, tmp_path):
        """Backend cleanup should remove only owned NetApp TLS files."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend_dir = tmp_path / "etc/cinder/cinder.conf.d"
        backend_dir.mkdir(parents=True)
        owned_files = [
            backend_dir / "ontap01-netapp-ssl-cert.pem",
            backend_dir / "ontap01-netapp-private-key.pem",
            backend_dir / "ontap01-netapp-certificate.pem",
            backend_dir / "ontap01-netapp-ca-certificate.pem",
        ]
        for owned_file in owned_files:
            owned_file.write_text("STALE_MATERIAL\n")
        unrelated_file = backend_dir / "operator-managed.pem"
        unrelated_file.write_text("KEEP\n")

        service._remove_backend_files(service._existing_managed_backend_files(snap))

        assert all(not owned_file.exists() for owned_file in owned_files)
        assert unrelated_file.read_text() == "KEEP\n"

    def test_removing_nimble_backend_removes_owned_material_only(self, tmp_path):
        """Backend cleanup should remove owned Nimble CA material only."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        backend_dir.mkdir(parents=True)
        owned_file = backend_dir / "nimble01-nimble-verify-cert.pem"
        owned_file.write_text("STALE_NIMBLE_CA\n")
        unrelated_file = backend_dir / "operator-managed.pem"
        unrelated_file.write_text("KEEP\n")

        service._remove_backend_files(service._existing_managed_backend_files(snap))

        assert not owned_file.exists()
        assert unrelated_file.read_text() == "KEEP\n"

    def test_configure_preserves_active_tls_material_when_validation_fails(
        self, tmp_path
    ):
        """Invalid replacement config must not remove active TLS material."""
        service = cinder_volume.GenericCinderVolume()
        service.backend_contexts = Mock(
            side_effect=error.CinderError("Invalid configuration")
        )
        snap = Mock()
        snap.paths.common = tmp_path
        material_file = (
            tmp_path / "etc/cinder/cinder.conf.d/ontap01-netapp-private-key.pem"
        )
        material_file.parent.mkdir(parents=True)
        material_file.write_bytes(b"ACTIVE_PRIVATE_KEY")
        material_file.chmod(0o600)

        with pytest.raises(error.CinderError, match="Invalid configuration"):
            service.configure(snap)

        assert material_file.read_bytes() == b"ACTIVE_PRIVATE_KEY"
        assert material_file.stat().st_mode & 0o777 == 0o600

    def test_configure_preserves_active_files_when_rendering_fails(self, tmp_path):
        """A rendering failure must not clear active backend files."""
        service = cinder_volume.GenericCinderVolume()
        backend = context.BaseBackendContext("generic01", {})
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.backend_contexts = Mock(return_value=backends)
        service._prepare_configuration_files = Mock(
            side_effect=error.CinderError("Failed to prepare configuration files")
        )
        service.setup_dirs = Mock()
        snap = Mock()
        snap.paths.common = tmp_path
        active_file = (
            tmp_path / "etc/cinder/cinder.conf.d/ontap01-netapp-private-key.pem"
        )
        active_file.parent.mkdir(parents=True)
        active_file.write_bytes(b"ACTIVE_PRIVATE_KEY")

        with pytest.raises(error.CinderError, match="prepare configuration files"):
            service.configure(snap)

        assert active_file.read_bytes() == b"ACTIVE_PRIVATE_KEY"
        service.setup_dirs.assert_not_called()

    def test_configure_prunes_only_stale_files_after_success(self, tmp_path):
        """Successful configure should preserve desired files and remove stale ones."""
        service = cinder_volume.GenericCinderVolume()
        backend = context.BaseBackendContext("generic01", {})
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.backend_contexts = Mock(return_value=backends)
        service._prepare_configuration_files = Mock(return_value=[])
        service._write_configuration_files = Mock(return_value=[])
        service.start_services = Mock()
        snap = Mock()
        snap.paths.common = tmp_path
        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        backend_dir.mkdir(parents=True)
        desired_file = backend_dir / "generic01.conf"
        desired_file.write_bytes(b"ACTIVE_CONFIG\n")
        stale_file = backend_dir / "removed.conf"
        stale_file.write_bytes(b"STALE_CONFIG\n")

        service.configure(snap)

        assert desired_file.read_bytes() == b"ACTIVE_CONFIG\n"
        assert not stale_file.exists()

    def test_prune_failure_aborts_configuration(self, tmp_path):
        """Incomplete stale-file cleanup must fail configuration."""
        service = cinder_volume.GenericCinderVolume()
        backend = context.BaseBackendContext("generic01", {})
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.backend_contexts = Mock(return_value=backends)
        service._prepare_configuration_files = Mock(return_value=[])
        service._write_configuration_files = Mock(return_value=[])
        service.start_services = Mock()
        snap = Mock()
        snap.paths.common = tmp_path
        stale_file = tmp_path / context.ETC_CINDER_D_CONF_DIR / "removed.conf"
        stale_file.parent.mkdir(parents=True)
        stale_file.write_bytes(b"STALE_CONFIG\n")

        with (
            patch.object(Path, "unlink", side_effect=PermissionError("denied")),
            pytest.raises(error.CinderError, match="remove managed backend files"),
        ):
            service.configure(snap)

        service.start_services.assert_not_called()

    def test_prune_only_change_is_reported_for_service_restart(self, tmp_path):
        """Removing a stale backend file must be a restart-triggering change."""
        service = cinder_volume.GenericCinderVolume()
        backend = context.BaseBackendContext("generic01", {})
        backends = context.CinderBackendContexts(["generic01"], {"generic01": backend})
        service.backend_contexts = Mock(return_value=backends)
        service._prepare_configuration_files = Mock(return_value=[])
        service._write_configuration_files = Mock(return_value=[])
        service.start_services = Mock()
        snap = Mock()
        snap.paths.common = tmp_path
        stale_file = tmp_path / context.ETC_CINDER_D_CONF_DIR / "removed.conf"
        stale_file.parent.mkdir(parents=True)
        stale_file.write_bytes(b"STALE_CONFIG\n")

        service.configure(snap)

        modified, backend_files = service.start_services.call_args.args[1:]
        relative_stale = stale_file.relative_to(tmp_path)
        assert relative_stale in modified
        assert relative_stale in backend_files

    def test_configure_preserves_owned_material_when_configuration_fails(
        self, tmp_path
    ):
        """A failed configuration must preserve active materials."""
        service = cinder_volume.GenericCinderVolume()
        service.backend_contexts = Mock(
            side_effect=error.CinderError("At least one backend must be enabled")
        )
        snap = Mock()
        snap.paths.common = tmp_path
        material_file = (
            tmp_path / "etc/cinder/cinder.conf.d/ontap01-netapp-private-key.pem"
        )
        material_file.parent.mkdir(parents=True)
        material_file.write_bytes(b"STALE_PRIVATE_KEY")

        with pytest.raises(
            error.CinderError, match="At least one backend must be enabled"
        ):
            service.configure(snap)

        assert material_file.read_bytes() == b"STALE_PRIVATE_KEY"

    def test_cinder_conf_renders_cafile_when_ca_bundle_exists(self):
        """The template should render CA settings in the service-specific sections."""
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )

        rendered = env.get_template("cinder.conf.j2").render(
            snap_paths={"common": "/var/snap/cinder-volume/common"},
            settings={"debug": False, "enable_telemetry_notifications": False},
            rabbitmq={"url": "amqp://guest:guest@localhost:5672/"},
            database={"url": "mysql://cinder:secret@db/cinder"},
            cinder={
                "project_id": "project-id",
                "user_id": "user-id",
                "region_name": "RegionOne",
                "cluster": None,
                "cluster_ok": True,
                "image_volume_cache_enabled": False,
                "image_volume_cache_max_size_gb": 0,
                "image_volume_cache_max_count": 0,
            },
            ca={"bundle": "TEST_CA"},
            cinder_backends={"enabled_backends": "ceph", "cluster_ok": True},
        )

        assert (
            "cafile = /var/snap/cinder-volume/common/etc/ssl/certs/"
            "receive-ca-bundle.pem" in rendered
        )
        default_section = rendered[: rendered.index("\n[nova]\n")]
        assert (
            "glance_ca_certificates_file = "
            "/var/snap/cinder-volume/common/etc/ssl/certs/receive-ca-bundle.pem"
            in default_section
        )
        assert "glance_api_insecure = false" in default_section
        assert "\n[nova]\n" in rendered
        assert "\n[barbican]\n" in rendered
        assert "\n[glance]\n" in rendered
        nova_section = _get_section(rendered, "nova")
        barbican_section = _get_section(rendered, "barbican")
        glance_section = _get_section(rendered, "glance")
        assert "interface = internal" in nova_section
        assert "barbican_endpoint_type = internal" in barbican_section
        assert "glance_catalog_info = image:glance:internalURL" in default_section
        assert "valid_interfaces = internal" not in rendered
        assert "service_type = image" not in rendered
        assert "service_name = glance" not in rendered
        assert "region_name = RegionOne" in nova_section
        assert "region_name = RegionOne" in barbican_section
        assert "region_name = RegionOne" in glance_section
        cafile = "cafile = /var/snap/cinder-volume/common/etc/ssl/certs/receive-ca-bundle.pem"
        assert cafile in nova_section
        assert cafile in glance_section
        cafile = "verify_ssl_path = /var/snap/cinder-volume/common/etc/ssl/certs/receive-ca-bundle.pem"
        assert cafile in barbican_section
        assert "enabled_backends = ceph\ncafile =" not in rendered

    def test_cinder_conf_renders_nova_auth_when_identity_set(self):
        """The [nova] section should carry auth options when identity is set."""
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )

        rendered = env.get_template("cinder.conf.j2").render(
            snap_paths={"common": "/var/snap/cinder-volume/common"},
            settings={"debug": False, "enable_telemetry_notifications": False},
            rabbitmq={"url": "amqp://guest:guest@localhost:5672/"},
            database={"url": "mysql://cinder:secret@db/cinder"},
            cinder={
                "project_id": "project-id",
                "user_id": "user-id",
                "region_name": "RegionOne",
                "cluster": None,
                "cluster_ok": True,
                "image_volume_cache_enabled": False,
                "image_volume_cache_max_size_gb": 0,
                "image_volume_cache_max_count": 0,
            },
            identity={
                "auth_url": "http://keystone.internal/openstack-keystone/v3",
                "username": "cinder-volume",
                "password": "secret",
                "project_name": "services",
                "user_domain_name": "service_domain",
                "project_domain_name": "service_domain",
            },
            ca={"bundle": None},
            cinder_backends={"enabled_backends": "ceph", "cluster_ok": True},
        )

        nova_section = _get_section(rendered, "nova")
        assert "interface = internal" in nova_section
        assert "auth_type = password" in nova_section
        assert (
            "auth_url = http://keystone.internal/openstack-keystone/v3" in nova_section
        )
        assert "username = cinder-volume" in nova_section
        assert "password = secret" in nova_section
        assert "project_name = services" in nova_section
        assert "user_domain_name = service_domain" in nova_section
        assert "project_domain_name = service_domain" in nova_section

    def test_cinder_conf_skips_nova_auth_when_identity_unset(self):
        """The [nova] section should have no auth options without identity."""
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )

        rendered = env.get_template("cinder.conf.j2").render(
            snap_paths={"common": "/var/snap/cinder-volume/common"},
            settings={"debug": False, "enable_telemetry_notifications": False},
            rabbitmq={"url": "amqp://guest:guest@localhost:5672/"},
            database={"url": "mysql://cinder:secret@db/cinder"},
            cinder={
                "project_id": "project-id",
                "user_id": "user-id",
                "region_name": "RegionOne",
                "cluster": None,
                "cluster_ok": True,
                "image_volume_cache_enabled": False,
                "image_volume_cache_max_size_gb": 0,
                "image_volume_cache_max_count": 0,
            },
            identity={
                "auth_url": None,
                "username": None,
                "password": None,
                "project_name": None,
                "user_domain_name": None,
                "project_domain_name": None,
            },
            ca={"bundle": None},
            cinder_backends={"enabled_backends": "ceph", "cluster_ok": True},
        )

        nova_section = _get_section(rendered, "nova")
        assert "interface = internal" in nova_section
        assert "auth_type" not in nova_section
        assert "auth_url" not in nova_section

    def test_cinder_conf_skips_ca_settings_when_ca_bundle_missing(self):
        """The template should omit CA settings but keep sections when no CA bundle."""
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )

        rendered = env.get_template("cinder.conf.j2").render(
            snap_paths={"common": "/var/snap/cinder-volume/common"},
            settings={"debug": False, "enable_telemetry_notifications": False},
            rabbitmq={"url": "amqp://guest:guest@localhost:5672/"},
            database={"url": "mysql://cinder:secret@db/cinder"},
            cinder={
                "project_id": "project-id",
                "user_id": "user-id",
                "region_name": None,
                "cluster": None,
                "cluster_ok": True,
                "image_volume_cache_enabled": False,
                "image_volume_cache_max_size_gb": 0,
                "image_volume_cache_max_count": 0,
            },
            ca={"bundle": None},
            cinder_backends={"enabled_backends": "ceph", "cluster_ok": True},
        )

        assert "glance_ca_certificates_file =" not in rendered
        assert "glance_api_insecure = false" not in rendered
        default_section = rendered[: rendered.index("\n[nova]\n")]
        assert "glance_catalog_info = image:glance:internalURL" in default_section
        assert "cafile =" not in rendered
        assert "region_name =" not in rendered
        assert "\n[nova]\n" in rendered
        assert "\n[barbican]\n" in rendered
        assert "\n[glance]\n" in rendered

    def test_cinder_conf_renders_internal_client_sections_when_region_is_set(self):
        """Render peer sections with internal endpoints when region exists."""
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )

        rendered = env.get_template("cinder.conf.j2").render(
            snap_paths={"common": "/var/snap/cinder-volume/common"},
            settings={"debug": False, "enable_telemetry_notifications": False},
            rabbitmq={"url": "amqp://guest:guest@localhost:5672/"},
            database={"url": "mysql://cinder:secret@db/cinder"},
            cinder={
                "project_id": "project-id",
                "user_id": "user-id",
                "region_name": "RegionOne",
                "cluster": None,
                "cluster_ok": True,
                "image_volume_cache_enabled": False,
                "image_volume_cache_max_size_gb": 0,
                "image_volume_cache_max_count": 0,
            },
            ca={"bundle": None},
            cinder_backends={"enabled_backends": "ceph", "cluster_ok": True},
        )

        assert "glance_ca_certificates_file =" not in rendered
        assert "\n[nova]\n" in rendered
        assert "\n[barbican]\n" in rendered
        assert "\n[glance]\n" in rendered
        default_section = rendered[: rendered.index("\n[nova]\n")]
        nova_section = _get_section(rendered, "nova")
        barbican_section = _get_section(rendered, "barbican")
        glance_section = _get_section(rendered, "glance")
        assert "interface = internal" in nova_section
        assert "barbican_endpoint_type = internal" in barbican_section
        assert "glance_catalog_info = image:glance:internalURL" in default_section
        assert "valid_interfaces = internal" not in rendered
        assert "service_type = image" not in rendered
        assert "service_name = glance" not in rendered
        assert "region_name = RegionOne" in nova_section
        assert "region_name = RegionOne" in barbican_section
        assert "region_name = RegionOne" in glance_section
        assert "cafile =" not in nova_section
        assert "verify_ssl_path =" not in barbican_section
        assert "cafile =" not in glance_section

    def test_cinder_conf_renders_cluster_when_supported_and_set(self):
        """Cluster should be rendered when all enabled backends support it."""
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )

        rendered = env.get_template("cinder.conf.j2").render(
            snap_paths={"common": "/var/snap/cinder-volume/common"},
            settings={"debug": False, "enable_telemetry_notifications": False},
            rabbitmq={"url": "amqp://guest:guest@localhost:5672/"},
            database={"url": "mysql://cinder:secret@db/cinder"},
            cinder={
                "project_id": "project-id",
                "user_id": "user-id",
                "region_name": None,
                "cluster": "cinder-cluster-a",
                "image_volume_cache_enabled": False,
                "image_volume_cache_max_size_gb": 0,
                "image_volume_cache_max_count": 0,
            },
            ca={"bundle": None},
            cinder_backends={"enabled_backends": "ceph", "cluster_ok": True},
        )

        default_section = rendered[: rendered.index("\n[nova]\n")]
        assert "cluster = cinder-cluster-a" in default_section

    def test_cinder_conf_skips_cluster_when_backend_does_not_support_it(self):
        """Cluster should not be rendered when any enabled backend blocks it."""
        env = jinja2.Environment(
            loader=jinja2.FileSystemLoader(
                Path(cinder_volume.__file__).parent / "templates"
            )
        )

        rendered = env.get_template("cinder.conf.j2").render(
            snap_paths={"common": "/var/snap/cinder-volume/common"},
            settings={"debug": False, "enable_telemetry_notifications": False},
            rabbitmq={"url": "amqp://guest:guest@localhost:5672/"},
            database={"url": "mysql://cinder:secret@db/cinder"},
            cinder={
                "project_id": "project-id",
                "user_id": "user-id",
                "region_name": None,
                "cluster": "cinder-cluster-a",
                "image_volume_cache_enabled": False,
                "image_volume_cache_max_size_gb": 0,
                "image_volume_cache_max_count": 0,
            },
            ca={"bundle": None},
            cinder_backends={"enabled_backends": "hitachi", "cluster_ok": False},
        )

        assert "cluster = cinder-cluster-a" not in rendered

    def _configure_with(self, service, backends, tmp_path):
        service.backend_contexts = Mock(return_value=backends)
        service._prepare_configuration_files = Mock(return_value=[])
        service._write_configuration_files = Mock(return_value=[])
        service.start_services = Mock()
        snap = Mock()
        snap.paths.common = tmp_path
        service.configure(snap)

    def test_configure_prunes_removed_ceph_backend_files(self, tmp_path):
        """A removed ceph backend's ceph.conf and keyring are deleted (P10)."""
        service = cinder_volume.GenericCinderVolume()
        kept = context.CephBackendContext("ceph-a", {})
        backends = context.CinderBackendContexts(["ceph-a"], {"ceph-a": kept})
        ceph_dir = tmp_path / context.ETC_CEPH
        ceph_dir.mkdir(parents=True)
        for name in ("ceph-a", "ceph-old"):
            (ceph_dir / f"{name}.conf").write_text("conf\n")
            (ceph_dir / f"ceph.client.{name}.keyring").write_text("key\n")

        self._configure_with(service, backends, tmp_path)

        assert (ceph_dir / "ceph-a.conf").exists()
        assert (ceph_dir / "ceph.client.ceph-a.keyring").exists()
        assert not (ceph_dir / "ceph-old.conf").exists()
        assert not (ceph_dir / "ceph.client.ceph-old.keyring").exists()

    def test_configure_keeps_unowned_files_in_etc_ceph(self, tmp_path):
        """Files not matching an owned pattern are left alone."""
        service = cinder_volume.GenericCinderVolume()
        kept = context.CephBackendContext("ceph-a", {})
        backends = context.CinderBackendContexts(["ceph-a"], {"ceph-a": kept})
        ceph_dir = tmp_path / context.ETC_CEPH
        ceph_dir.mkdir(parents=True)
        (ceph_dir / "rbdmap").write_text("keep\n")

        self._configure_with(service, backends, tmp_path)

        assert (ceph_dir / "rbdmap").exists()

    def test_configure_prunes_all_backend_files_when_last_backend_removed(
        self, tmp_path
    ):
        """Removing the last backend deletes its files and stops the service."""
        service = cinder_volume.GenericCinderVolume()
        service.backend_contexts = Mock(
            side_effect=error.NoBackendsError("At least one backend must be enabled")
        )
        snap = Mock()
        snap.paths.common = tmp_path
        snap_services = {svc.name: Mock() for svc in services.services()}
        snap.services.list.return_value = snap_services
        ceph_dir = tmp_path / context.ETC_CEPH
        ceph_dir.mkdir(parents=True)
        (ceph_dir / "ceph-old.conf").write_text("conf\n")
        (ceph_dir / "ceph.client.ceph-old.keyring").write_text("key\n")
        (ceph_dir / "rbdmap").write_text("keep\n")
        backend_conf = tmp_path / context.ETC_CINDER_D_CONF_DIR / "ceph-old.conf"
        backend_conf.parent.mkdir(parents=True)
        backend_conf.write_text("[ceph-old]\n")

        with pytest.raises(error.NoBackendsError):
            service.configure(snap)

        assert not (ceph_dir / "ceph-old.conf").exists()
        assert not (ceph_dir / "ceph.client.ceph-old.keyring").exists()
        assert not backend_conf.exists()
        assert (ceph_dir / "rbdmap").exists()
        for snap_service in snap_services.values():
            snap_service.stop.assert_called_once_with(disable=True)

    def _last_backend_setup(self, tmp_path):
        """Snap with one removed ceph backend's files on disk."""
        service = cinder_volume.GenericCinderVolume()
        service.backend_contexts = Mock(
            side_effect=error.NoBackendsError("At least one backend must be enabled")
        )
        snap = Mock()
        snap.paths.common = tmp_path
        snap_services = {svc.name: Mock(enabled=True) for svc in services.services()}
        snap.services.list.return_value = snap_services
        ceph_dir = tmp_path / context.ETC_CEPH
        ceph_dir.mkdir(parents=True)
        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        backend_dir.mkdir(parents=True)
        files = {
            ceph_dir / "ceph-old.conf": (b"conf\n", 0o644),
            ceph_dir / "ceph.client.ceph-old.keyring": (b"key\n", 0o600),
            backend_dir / "ceph-old.conf": (b"[ceph-old]\n", 0o644),
        }
        for path, (content, mode) in files.items():
            path.write_bytes(content)
            path.chmod(mode)
        return service, snap, snap_services, files

    @staticmethod
    def _assert_files_intact(files):
        for path, (content, mode) in files.items():
            assert path.read_bytes() == content, path
            assert stat.S_IMODE(path.stat().st_mode) == mode, path

    def test_last_backend_unlink_failure_restores_files(self, tmp_path):
        """One file failing to go leaves all of them, and fails the change."""
        service, snap, snap_services, files = self._last_backend_setup(tmp_path)
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name == "ceph.client.ceph-old.keyring":
                raise PermissionError("denied")
            return real_unlink(path, *args, **kwargs)

        with (
            patch.object(Path, "unlink", unlink),
            pytest.raises(error.BackendRemovalError),
        ):
            service.configure(snap)

        self._assert_files_intact(files)
        for snap_service in snap_services.values():
            snap_service.stop.assert_not_called()

    def test_last_backend_stop_failure_restores_files(self, tmp_path):
        """Failing to stop the service puts the files back, and fails the change."""
        service, snap, snap_services, files = self._last_backend_setup(tmp_path)
        for snap_service in snap_services.values():
            snap_service.stop.side_effect = SnapCtlError(
                Mock(returncode=1), b"cannot stop"
            )

        with pytest.raises(error.BackendRemovalError, match="Failed to stop"):
            service.configure(snap)

        self._assert_files_intact(files)

    def test_last_backend_removal_retry_succeeds(self, tmp_path):
        """After a failed removal, the next configure finishes it."""
        service, snap, snap_services, files = self._last_backend_setup(tmp_path)
        for snap_service in snap_services.values():
            snap_service.stop.side_effect = SnapCtlError(
                Mock(returncode=1), b"cannot stop"
            )
        with pytest.raises(error.BackendRemovalError):
            service.configure(snap)

        for snap_service in snap_services.values():
            snap_service.stop.side_effect = None
        with pytest.raises(error.NoBackendsError):
            service.configure(snap)

        assert not any(path.exists() for path in files)
        for snap_service in snap_services.values():
            snap_service.stop.assert_called_with(disable=True)

    def test_stale_prune_failure_restores_removed_files(self, tmp_path):
        """Two-to-one: a failed prune leaves every stale file in place."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap.paths.common = tmp_path
        backend_dir = tmp_path / context.ETC_CINDER_D_CONF_DIR
        backend_dir.mkdir(parents=True)
        first = backend_dir / "a-removed.conf"
        second = backend_dir / "b-removed.conf"
        first.write_bytes(b"[a-removed]\n")
        second.write_bytes(b"[b-removed]\n")
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == second:
                raise PermissionError("denied")
            return real_unlink(path, *args, **kwargs)

        with (
            patch.object(Path, "unlink", unlink),
            pytest.raises(error.BackendRemovalError),
        ):
            service._remove_backend_files([first, second])

        assert first.read_bytes() == b"[a-removed]\n"
        assert second.read_bytes() == b"[b-removed]\n"

    def test_start_services_enables_disabled_service(self):
        """A service disabled with the last backend comes back enabled."""
        service = cinder_volume.GenericCinderVolume()
        snap = Mock()
        snap_services = {svc.name: Mock(enabled=False) for svc in services.services()}
        snap.services.list.return_value = snap_services

        service.start_services(snap, [], [])

        for snap_service in snap_services.values():
            snap_service.start.assert_called_once_with(enable=True)
            snap_service.restart.assert_not_called()

    def test_configure_hook_fails_on_backend_removal_error(self, tmp_path):
        """A failed removal must fail the hook, so snapd rejects the change."""
        snap = Mock()
        snap.paths.common = tmp_path
        snap.config.get_options.return_value.as_dict.return_value = {}
        with (
            patch.object(
                cinder_volume.GenericCinderVolume,
                "configure",
                side_effect=error.BackendRemovalError("Failed to stop service"),
            ),
            pytest.raises(error.BackendRemovalError),
        ):
            cinder_volume.GenericCinderVolume.configure_hook(snap)

    def test_configure_hook_still_tolerates_incomplete_configuration(self, tmp_path):
        """Other configuration errors keep the hook succeeding, as before."""
        snap = Mock()
        snap.paths.common = tmp_path
        snap.config.get_options.return_value.as_dict.return_value = {}
        with patch.object(
            cinder_volume.GenericCinderVolume,
            "configure",
            side_effect=error.NoBackendsError("At least one backend must be enabled"),
        ):
            cinder_volume.GenericCinderVolume.configure_hook(snap)

    def _applied_setup(self, tmp_path):
        """A ceph backend whose three files each render as their filename."""
        service = cinder_volume.GenericCinderVolume()
        ctx = context.CephBackendContext("ceph-a", {})
        backends = context.CinderBackendContexts(["ceph-a"], {"ceph-a": ctx})
        service.backend_contexts = Mock(return_value=backends)
        prepared = [(tpl, f"{tpl.filename}\n".encode()) for tpl in ctx.template_files()]
        service._prepare_configuration_files = Mock(return_value=prepared)
        snap = Mock()
        snap.paths.common = tmp_path
        paths = []
        for tpl, content in prepared:
            path = tmp_path / tpl.output_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            paths.append(path)
        return service, snap, paths

    def test_backend_applied_when_files_match(self, tmp_path):
        service, snap, _ = self._applied_setup(tmp_path)
        assert service.backend_applied(snap, "ceph-a")

    @pytest.mark.parametrize("name", ["ceph-a.conf", "ceph.client.ceph-a.keyring"])
    def test_backend_not_applied_when_file_missing(self, tmp_path, name):
        """The review case: an old ceph.conf but no rendered keyring."""
        service, snap, paths = self._applied_setup(tmp_path)
        for path in paths:
            if path.name == name:
                path.unlink()
        assert not service.backend_applied(snap, "ceph-a")

    def test_backend_not_applied_when_any_file_stale(self, tmp_path):
        """Each of the stanza, ceph.conf and keyring must match."""
        service, snap, paths = self._applied_setup(tmp_path)
        for path in paths:
            original = path.read_bytes()
            path.write_bytes(b"stale\n")
            assert not service.backend_applied(snap, "ceph-a"), path
            path.write_bytes(original)

    def test_backend_not_applied_when_configuration_rejected(self, tmp_path):
        """Files from an earlier accepted config do not count."""
        service, snap, _ = self._applied_setup(tmp_path)
        service.backend_contexts = Mock(
            side_effect=error.CinderError("Invalid configuration")
        )
        assert not service.backend_applied(snap, "ceph-a")

    def test_backend_not_applied_for_unknown_backend(self, tmp_path):
        service, snap, _ = self._applied_setup(tmp_path)
        assert not service.backend_applied(snap, "ceph-b")

    def test_owned_files_match_rendered_names(self):
        """owned_files and the template file names cannot drift apart."""
        ctx = context.CephBackendContext("ceph-a", {})
        rendered = {
            tpl.dest / tpl.filename
            for tpl in ctx.template_files()
            if tpl.dest == context.ETC_CEPH
        }
        assert rendered == set(ctx.owned_files)


class TestSnapFeatures:
    """Hooks advertise snap features, bound to the revision that set them."""

    REVISION = "1234"

    def _snap(self, tmp_path, revision=REVISION):
        snap = Mock()
        snap.paths.common = tmp_path
        snap.revision = revision
        snap.config.get_options.return_value.as_dict.return_value = {}
        return snap

    @pytest.mark.parametrize("hook", ["install_hook", "configure_hook"])
    def test_hooks_advertise_pure_replication_ssl_cert(self, hook, tmp_path):
        """Charms compare this value with the installed snap revision."""
        snap = self._snap(tmp_path)
        with (
            patch.object(cinder_volume.GenericCinderVolume, "install"),
            patch.object(cinder_volume.GenericCinderVolume, "configure"),
        ):
            getattr(cinder_volume.GenericCinderVolume, hook)(snap)

        snap.config.set.assert_any_call(
            {"features.pure-replication-ssl-cert": self.REVISION}
        )

    @pytest.mark.parametrize("hook", ["install_hook", "configure_hook"])
    def test_features_advertised_when_configuration_incomplete(self, hook, tmp_path):
        """The marker is set even before the snap is fully configured."""
        snap = self._snap(tmp_path)
        with (
            patch.object(
                cinder_volume.GenericCinderVolume,
                "install",
                side_effect=error.CinderError("incomplete"),
            ),
            patch.object(
                cinder_volume.GenericCinderVolume,
                "configure",
                side_effect=error.CinderError("incomplete"),
            ),
        ):
            getattr(cinder_volume.GenericCinderVolume, hook)(snap)

        snap.config.set.assert_any_call(
            {"features.pure-replication-ssl-cert": self.REVISION}
        )

    @pytest.mark.parametrize(
        "revision, expected",
        [("1234", "1234"), (158, "158"), ("x1", "x1")],
        ids=["store", "numeric", "try"],
    )
    def test_marker_is_revision_string(self, tmp_path, revision, expected):
        """The value is always a string, including for snap try revisions."""
        snap = self._snap(tmp_path, revision)
        cinder_volume.set_snap_features(snap)

        snap.config.set.assert_called_once_with(
            {"features.pure-replication-ssl-cert": expected}
        )
        assert isinstance(
            snap.config.set.call_args.args[0]["features.pure-replication-ssl-cert"], str
        )


def _snapctl_error():
    """A SnapCtlError as snaphelpers raises it for a failed snapctl call."""
    return SnapCtlError(Mock(returncode=1), b"snapctl failed")


def _snap_with_config(tmp_path, config):
    """A snap mock whose get_options returns slices of a nested config."""
    snap = Mock()
    snap.paths.common = tmp_path
    snap.config.get_options.side_effect = lambda *keys: Mock(
        as_dict=Mock(return_value={k: config[k] for k in keys if k in config})
    )
    return snap


class TestRefreshTLSStash:
    """TLS material is kept away from older revisions during a refresh."""

    BACKEND = {
        "volume-backend-name": "pure01",
        "san-ip": "10.0.0.1",
        "pure-api-token": "token",
    }
    CA_KEY = "replication-driver-ssl-cert"

    def test_stash_moves_ca_out_of_backend_namespace(self, tmp_path):
        """The CA goes to tls-stash and is unset from pure.<backend>."""
        snap = _snap_with_config(
            tmp_path, {"pure": {"pure01": {**self.BACKEND, self.CA_KEY: "CA"}}}
        )

        cinder_volume.stash_tls_material(snap)

        snap.config.set.assert_called_once_with(
            {f"tls-stash.pure.pure01.{self.CA_KEY}": "CA"}
        )
        snap.config.unset.assert_called_once_with([f"pure.pure01.{self.CA_KEY}"])
        calls = [c[0] for c in snap.config.mock_calls if c[0] in ("set", "unset")]
        assert calls == ["set", "unset"]

    def test_stash_without_ca_changes_nothing(self, tmp_path):
        """Backends without TLS material leave snap config alone."""
        snap = _snap_with_config(tmp_path, {"pure": {"pure01": self.BACKEND}})

        cinder_volume.stash_tls_material(snap)

        snap.config.set.assert_not_called()
        snap.config.unset.assert_not_called()

    def test_restore_moves_ca_back_and_clears_stash(self, tmp_path):
        """A revision that knows the stash puts the CA back where it was."""
        snap = _snap_with_config(
            tmp_path,
            {
                "pure": {"pure01": self.BACKEND},
                "tls-stash": {"pure": {"pure01": {self.CA_KEY: "CA"}}},
            },
        )

        cinder_volume.restore_tls_material(snap)

        snap.config.set.assert_called_once_with({f"pure.pure01.{self.CA_KEY}": "CA"})
        snap.config.unset.assert_called_once_with(["tls-stash"])

    def test_restore_skips_removed_backends_and_newer_values(self, tmp_path):
        """Stale entries are dropped; a value set since the refresh wins."""
        snap = _snap_with_config(
            tmp_path,
            {
                "pure": {"pure01": {**self.BACKEND, self.CA_KEY: "NEW"}},
                "tls-stash": {
                    "pure": {
                        "pure01": {self.CA_KEY: "OLD"},
                        "gone": {self.CA_KEY: "CA"},
                    }
                },
            },
        )

        cinder_volume.restore_tls_material(snap)

        snap.config.set.assert_not_called()
        snap.config.unset.assert_called_once_with(["tls-stash"])

    def test_restore_without_stash_changes_nothing(self, tmp_path):
        """Ordinary configure runs do not touch snap config."""
        snap = _snap_with_config(tmp_path, {"pure": {"pure01": self.BACKEND}})

        cinder_volume.restore_tls_material(snap)

        snap.config.set.assert_not_called()
        snap.config.unset.assert_not_called()

    def test_pre_refresh_hook_aborts_when_stash_fails(self, tmp_path):
        """A failed snapctl call aborts the refresh instead of exposing the CA."""
        snap = Mock()
        snap.paths.common = tmp_path
        snap.config.get_options.side_effect = _snapctl_error()

        with pytest.raises(error.TLSMaterialStashError):
            cinder_volume.GenericCinderVolume.pre_refresh_hook(snap)

    def test_pre_refresh_hook_survives_unexpected_errors(self, tmp_path):
        """A bug must not abort every refresh, including the one fixing it."""
        snap = Mock()
        snap.paths.common = tmp_path
        snap.config.get_options.side_effect = RuntimeError("snapctl failed")

        cinder_volume.GenericCinderVolume.pre_refresh_hook(snap)

    def test_configure_hook_restores_before_configuring(self, tmp_path):
        """The CA is back in place before the backend is rendered."""
        snap = _snap_with_config(
            tmp_path,
            {
                "pure": {"pure01": self.BACKEND},
                "tls-stash": {"pure": {"pure01": {self.CA_KEY: "CA"}}},
            },
        )
        order = []
        snap.config.set.side_effect = lambda options: order.append(("set", options))

        with patch.object(
            cinder_volume.GenericCinderVolume,
            "configure",
            side_effect=lambda snap: order.append(("configure", None)),
        ):
            cinder_volume.GenericCinderVolume.configure_hook(snap)

        restored = ("set", {f"pure.pure01.{self.CA_KEY}": "CA"})
        assert order.index(restored) < order.index(("configure", None))

    def test_configure_hook_continues_when_restore_fails(self, tmp_path):
        """A failed restore must not stop the backend from being configured."""
        snap = Mock()
        snap.paths.common = tmp_path
        snap.config.get_options.side_effect = _snapctl_error()

        with patch.object(cinder_volume.GenericCinderVolume, "configure") as configure:
            cinder_volume.GenericCinderVolume.configure_hook(snap)

        configure.assert_called_once_with(snap)

    def test_configure_hook_surfaces_unexpected_errors(self, tmp_path):
        """Only snapctl failures are tolerated; bugs fail the hook."""
        snap = Mock()
        snap.paths.common = tmp_path
        snap.config.get_options.side_effect = RuntimeError("bug")

        with (
            patch.object(cinder_volume.GenericCinderVolume, "configure"),
            pytest.raises(RuntimeError),
        ):
            cinder_volume.GenericCinderVolume.configure_hook(snap)

    @pytest.mark.parametrize("function", ["stash_tls_material", "restore_tls_material"])
    def test_snapctl_failures_raise_stash_error(self, tmp_path, function):
        """Failed snapctl calls are reported as TLSMaterialStashError."""
        snap = Mock()
        snap.paths.common = tmp_path
        snap.config.get_options.side_effect = _snapctl_error()

        with pytest.raises(error.TLSMaterialStashError):
            getattr(cinder_volume, function)(snap)

    def test_pre_refresh_hook_is_registered(self):
        """The pre-refresh hook is generated from this entry point."""
        import tomllib

        pyproject = Path(__file__).parents[1] / "pyproject.toml"
        hooks = tomllib.loads(pyproject.read_text())["project"]["entry-points"][
            "snaphelpers.hooks"
        ]

        assert hooks["pre-refresh"] == (
            "cinder_volume.cinder_volume:GenericCinderVolume.pre_refresh_hook"
        )
