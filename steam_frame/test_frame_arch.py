import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import frame_arch


class RuntimeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.environment = frame_arch.Environment(self.temporary.name, "test")
        self.directory = self.environment.directory
        self.directory.mkdir()
        self.environment.config = {"storage_driver": "overlay", "cgroup_manager": "systemd"}
        self.runtime = self.directory / "run"
        self.stamp = self.directory / "boot-id"
        self.boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def old_runtime(self):
        self.runtime.mkdir()
        mount = self.runtime / "crun" / "container" / "tmpmount"
        mount.mkdir(parents=True)
        (mount / "old-state").write_text("stale")
        self.stamp.write_text("previous-boot\n")

    def remove_in_namespace(self, command, *, env):
        self.assertEqual(command, self.environment.podman_command(
            "unshare", "rm", "-rf", "--", command[-1],
        ))
        stale = Path(command[-1])
        self.assertEqual(stale.parent, self.directory)
        self.assertTrue(stale.name.startswith("run-stale-"))
        self.assertEqual(env["XDG_RUNTIME_DIR"], str(self.runtime))
        self.assertEqual(env["TMPDIR"], str(self.runtime / "tmp"))
        self.assertTrue((self.runtime / "tmp").is_dir())
        self.assertEqual(self.stamp.read_text().strip(), self.boot_id)
        shutil.rmtree(stale)

    def test_reboot_removes_only_stale_runtime_in_namespace(self):
        self.old_runtime()
        for name in ("storage", "home", "cipher"):
            (self.directory / name).mkdir()
            (self.directory / name / "keep").write_text(name)
        with patch("frame_arch.run", side_effect=self.remove_in_namespace) as command:
            self.environment.engine_environment()
        command.assert_called_once()
        self.assertFalse((self.runtime / "crun").exists())
        self.assertEqual(list(self.directory.glob("run-stale-*")), [])
        for name in ("storage", "home", "cipher"):
            self.assertEqual((self.directory / name / "keep").read_text(), name)

    def test_failed_cleanup_is_reported_and_retried_without_resetting_runtime(self):
        self.old_runtime()
        failure = subprocess.CalledProcessError(1, ["podman", "unshare"])
        with patch("frame_arch.run", side_effect=failure):
            with self.assertRaises(subprocess.CalledProcessError):
                self.environment.engine_environment()
        stale = list(self.directory.glob("run-stale-*"))
        self.assertEqual(len(stale), 1)
        self.assertTrue((stale[0] / "crun" / "container" / "tmpmount" / "old-state").is_file())
        (self.runtime / "current-state").write_text("keep")
        with patch("frame_arch.run", side_effect=self.remove_in_namespace) as command:
            self.environment.engine_environment()
        command.assert_called_once()
        self.assertEqual((self.runtime / "current-state").read_text(), "keep")
        self.assertEqual(list(self.directory.glob("run-stale-*")), [])

    def test_second_reboot_retries_all_pending_runtime_directories(self):
        self.old_runtime()
        with patch("frame_arch.run", side_effect=subprocess.CalledProcessError(1, ["podman"])):
            with self.assertRaises(subprocess.CalledProcessError):
                self.environment.engine_environment()
        (self.runtime / "next-stale-state").write_text("stale")
        self.stamp.write_text("another-previous-boot\n")
        with patch("frame_arch.run", side_effect=self.remove_in_namespace) as command:
            self.environment.engine_environment()
        self.assertEqual(command.call_count, 2)
        self.assertEqual(list(self.directory.glob("run-stale-*")), [])
        self.assertFalse((self.runtime / "next-stale-state").exists())

    def test_current_boot_preserves_runtime_without_podman_cleanup(self):
        self.runtime.mkdir()
        (self.runtime / "current-state").write_text("keep")
        self.stamp.write_text(self.boot_id + "\n")
        with patch("frame_arch.run") as command:
            self.environment.engine_environment()
        command.assert_not_called()
        self.assertEqual((self.runtime / "current-state").read_text(), "keep")

    def test_runtime_symlink_is_rejected(self):
        self.runtime.symlink_to(self.directory / "storage", target_is_directory=True)
        with patch("frame_arch.run") as command:
            with self.assertRaisesRegex(frame_arch.Error, "Runtime directory must not be a symlink"):
                self.environment.engine_environment()
        command.assert_not_called()

    def test_stale_runtime_symlink_is_rejected(self):
        (self.directory / "run-stale-link").symlink_to(self.directory, target_is_directory=True)
        with patch("frame_arch.run") as command:
            with self.assertRaisesRegex(frame_arch.Error, "Unexpected stale runtime directory"):
                self.environment.engine_environment()
        command.assert_not_called()

    def test_engine_environment_remains_isolated(self):
        overrides = (
            "CONTAINER_HOST", "CONTAINER_CONNECTION", "CONTAINERS_STORAGE_CONF",
            "CONTAINERS_CONF_OVERRIDE", "PODMAN_CONNECTIONS_CONF", "STORAGE_OPTS",
        )
        with patch.dict(os.environ, {key: "host-override" for key in overrides}):
            environment = self.environment.engine_environment()
        for key in overrides:
            self.assertNotIn(key, environment)
        self.assertEqual(environment["CONTAINERS_CONF"], str(self.directory / "containers.conf"))


class EnterArgumentTests(unittest.TestCase):
    def parse(self, *words):
        return frame_arch.parse_args(["enter", *words])

    def test_name_and_command_are_optional(self):
        for words, name, command in (
            ([], None, []),
            (["--", "ls", "-l"], None, ["ls", "-l"]),
            (["work"], "work", []),
            (["work", "--", "ls", "-l"], "work", ["ls", "-l"]),
        ):
            args = self.parse(*words)
            self.assertEqual((args.name, args.command), (name, command))

    def test_list_environments_is_sorted_and_requires_marker(self):
        with tempfile.TemporaryDirectory() as root:
            for name, marked in (("b", True), ("a", True), ("partial", False)):
                (Path(root) / name).mkdir()
                if marked:
                    (Path(root) / name / frame_arch.MARKER).write_text("{}")
            self.assertEqual(frame_arch.list_environments(root), ["a", "b"])

    def test_remote_list_leaves_stdin_for_the_command(self):
        args = frame_arch.parse_args(["--ssh", "user@host", "list"])
        result = subprocess.CompletedProcess([], 0, stdout="a\n")
        with patch.object(frame_arch, "run", return_value=result) as run:
            self.assertEqual(frame_arch.remote_list(args), ["a"])
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_zink_is_forced_on_every_entry(self):
        self.assertEqual(frame_arch.GRAPHICS_ENV, {
            "MESA_LOADER_DRIVER_OVERRIDE": "zink", "GALLIUM_DRIVER": "zink",
        })


class LiveDevTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.environment = frame_arch.Environment(self.temporary.name, "test")
        self.environment.directory.mkdir()
        self.environment.config = {
            "storage_driver": "overlay", "uid": 1000, "gid": 1000, "user": "u",
            "host_home": "/home/u", "home_mode": "shared",
        }

    def test_usb_is_never_a_fixed_bind_mount(self):
        with patch.object(self.environment, "podman") as podman:
            self.environment.create_container()
        arguments = podman.call_args.args
        volumes = [arguments[i + 1] for i, a in enumerate(arguments) if a == "--volume"]
        self.assertIn(f"/dev:{frame_arch.LIVE_DEV}:rw,rslave", volumes)
        self.assertFalse(any("/dev/bus" in volume for volume in volumes))

    def test_link_script_is_valid_shell(self):
        subprocess.run(["sh", "-n", "-c", frame_arch.LINK_DEV_BUS], check=True)

    def info(self, running, destinations):
        return {"State": {"Running": running}, "Mounts": [{"Destination": d} for d in destinations]}

    def test_current_container_is_left_alone(self):
        with patch.object(self.environment, "inspect", return_value=self.info(True, [frame_arch.LIVE_DEV])), \
                patch.object(self.environment, "recreate_container") as recreate:
            self.assertTrue(self.environment.ensure_live_dev())
        recreate.assert_not_called()

    def test_stopped_old_container_is_upgraded(self):
        info = self.info(False, ["/dev/bus/usb"])
        with patch.object(self.environment, "inspect", return_value=info), \
                patch.object(self.environment, "recreate_container") as recreate:
            self.assertTrue(self.environment.ensure_live_dev())
        recreate.assert_called_once()
        self.assertIs(recreate.call_args.args[0], info)

    def test_running_old_container_is_not_disturbed(self):
        with patch.object(self.environment, "inspect", return_value=self.info(True, [])), \
                patch.object(self.environment, "recreate_container") as recreate, \
                patch("sys.stderr"):
            self.assertFalse(self.environment.ensure_live_dev())
        recreate.assert_not_called()


class RunLogTests(unittest.TestCase):
    def test_failure_prints_only_this_commands_output(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "create.log"
            log.write_text("old pacman output\n")
            with patch("sys.stderr") as stderr, self.assertRaises(subprocess.CalledProcessError):
                frame_arch.run(["sh", "-c", "echo new failure; exit 1"], log=log)
            printed = "".join(call.args[0] for call in stderr.write.call_args_list)
            self.assertIn("new failure", printed)
            self.assertNotIn("old pacman output", printed)
            self.assertIn("old pacman output", log.read_text())


class StaleScopeTests(unittest.TestCase):
    CONTAINER_ID = "a" * 64
    UNIT = f"libpod-{'a' * 64}.scope"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.environment = frame_arch.Environment(self.temporary.name, "test")
        self.environment.directory.mkdir()
        self.environment.config = {"storage_driver": "overlay", "cgroup_manager": "systemd"}

    def info(self, running=False, container_id=None):
        return {
            "Id": self.CONTAINER_ID if container_id is None else container_id,
            "State": {"Running": running},
        }

    def clear_props(self):
        return {"LoadState": "not-found", "ActiveState": "inactive", "FragmentPath": ""}

    def active_props(self):
        return {
            "LoadState": "loaded",
            "ActiveState": "active",
            "FragmentPath": f"/run/user/1000/systemd/transient/{self.UNIT}",
        }

    def failed_props(self):
        return {
            "LoadState": "loaded",
            "ActiveState": "failed",
            "FragmentPath": f"/run/user/1000/systemd/transient/{self.UNIT}",
        }

    def test_running_container_scope_is_untouched(self):
        with patch("shutil.which", return_value="/usr/bin/systemctl"), \
                patch("frame_arch.systemd_unit_properties") as query, \
                patch("subprocess.run") as run_cmd:
            self.environment.clear_stale_scope(info=self.info(running=True))
        query.assert_not_called()
        run_cmd.assert_not_called()

    def test_cgroupfs_container_skips_systemctl(self):
        self.environment.config["cgroup_manager"] = "cgroupfs"
        with patch("shutil.which", return_value="/usr/bin/systemctl"), \
                patch("frame_arch.systemd_unit_properties") as query:
            self.environment.clear_stale_scope(info=self.info(running=False))
        query.assert_not_called()

    def test_already_clear_scope_does_nothing(self):
        with patch("shutil.which", return_value="/usr/bin/systemctl"), \
                patch("frame_arch.systemd_unit_properties", return_value=self.clear_props()), \
                patch("subprocess.run") as run_cmd:
            self.environment.clear_stale_scope(info=self.info(running=False))
        run_cmd.assert_not_called()

    def test_stale_active_scope_is_stopped_before_start(self):
        with patch("shutil.which", return_value="/usr/bin/systemctl"), \
                patch("frame_arch.systemd_unit_properties", side_effect=[self.active_props(), self.clear_props()]), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run_cmd, \
                patch.object(self.environment, "inspect", return_value=self.info(running=False)), \
                patch.object(self.environment, "podman") as podman, \
                patch("sys.stderr"):
            self.environment.start_container()
        run_cmd.assert_called_once()
        self.assertEqual(run_cmd.call_args.args[0], ["systemctl", "--user", "stop", "--", self.UNIT])
        self.assertIs(run_cmd.call_args.kwargs["stdin"], subprocess.DEVNULL)
        runtime = f"/run/user/{os.getuid()}"
        self.assertEqual(run_cmd.call_args.kwargs["env"]["XDG_RUNTIME_DIR"], runtime)
        self.assertEqual(run_cmd.call_args.kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"], f"unix:path={runtime}/bus")
        podman.assert_called_once_with("start", "test", log=None)

    def test_stale_failed_scope_is_reset_without_stop(self):
        with patch("shutil.which", return_value="/usr/bin/systemctl"), \
                patch("frame_arch.systemd_unit_properties", side_effect=[
                    self.failed_props(), self.failed_props(), self.clear_props(),
                ]), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run_cmd, \
                patch("time.sleep"), \
                patch("sys.stderr"):
            self.environment.clear_stale_scope(info=self.info(running=False))
        run_cmd.assert_called_once()
        self.assertEqual(run_cmd.call_args.args[0], ["systemctl", "--user", "reset-failed", "--", self.UNIT])

    def test_scope_becoming_failed_after_stop_is_reset_once(self):
        with patch("shutil.which", return_value="/usr/bin/systemctl"), \
                patch("frame_arch.systemd_unit_properties", side_effect=[
                    self.active_props(), self.failed_props(), self.clear_props(),
                ]), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run_cmd, \
                patch("time.sleep"), \
                patch("sys.stderr"):
            self.environment.clear_stale_scope(info=self.info(running=False))
        commands = [call.args[0] for call in run_cmd.call_args_list]
        self.assertEqual(commands, [
            ["systemctl", "--user", "stop", "--", self.UNIT],
            ["systemctl", "--user", "reset-failed", "--", self.UNIT],
        ])

    def test_invalid_container_id_is_rejected(self):
        with patch("shutil.which", return_value="/usr/bin/systemctl"):
            with self.assertRaisesRegex(frame_arch.Error, "Invalid container identifier"):
                self.environment.clear_stale_scope(info=self.info(running=False, container_id="not-hex"))


if __name__ == "__main__":
    unittest.main()
