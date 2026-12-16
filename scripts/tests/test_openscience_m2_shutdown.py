"""The development stack must leave a still-busy workspace eligible for takeover."""
import json
import hashlib
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import openscience_m2_dev as stack
import openscience_per_user_dev as manager


class PostgresCapacityTrialTest(TestCase):
    def test_rf_pool_is_opt_in_and_limited_to_the_twenty_owner_gateway(self):
        with patch.dict(stack.os.environ, {}, clear=True):
            self.assertIsNone(stack.capacity_rf_slots("deploy-m6", True, "gateway"))
            for raw in ("", "1", "9", "8.0", " 8", "08", "-1"):
                stack.os.environ["OPENSCIENCE_M6_RF_SLOTS"] = raw
                with self.assertRaises(ValueError):
                    stack.capacity_rf_slots("deploy-m6", True, "gateway")
            for slots in range(2, 9):
                stack.os.environ["OPENSCIENCE_M6_RF_SLOTS"] = str(slots)
                self.assertEqual(stack.capacity_rf_slots("deploy-m6", True, "gateway"), slots)
            for args in (("dev", True, "gateway"), ("deploy-m6", False, "gateway"),
                         ("deploy-m6", True, None)):
                with self.assertRaises(ValueError):
                    stack.capacity_rf_slots(*args)

    def test_authority_pool_is_pinned_and_scoped_to_the_deepseek_station(self):
        with TemporaryDirectory() as tmp:
            wheel = Path(tmp).resolve() / "pool.whl"
            wheel.write_bytes(b"package")
            with patch.dict(stack.os.environ, {"OPENSCIENCE_M6_AUTH_POOL_WHEEL": str(wheel)}):
                for site, size in ((None, 160), (True, None)):
                    with self.assertRaisesRegex(ValueError, "DeepSeek station"):
                        stack.authority_pool_wheel(site, size)
                with self.assertRaisesRegex(ValueError, "pinned"):
                    stack.authority_pool_wheel(True, 160)
                with patch.object(stack, "AUTH_POOL_SHA256", hashlib.sha256(b"package").hexdigest()):
                    self.assertEqual(stack.authority_pool_wheel(True, 160), b"package")
            with patch.dict(stack.os.environ, {"OPENSCIENCE_M6_AUTH_POOL_WHEEL": ""}):
                self.assertIsNone(stack.authority_pool_wheel(None, None))

    def test_assistant_rf_shares_only_the_dedicated_station_chemistry_limit(self):
        with TemporaryDirectory() as tmp:
            platform = Path(tmp)
            file = platform / "policy.json"
            policy = stack.m3_entitlement_policy()
            policy["version"] = "capacity20-test-v1"
            pools = policy["tiers"]["member"]["pools"]
            self.assertEqual(pools["chemistry_small"], 50)
            pools["chemistry_small"] = 200
            file.write_text(json.dumps(policy))
            file.chmod(0o600)
            self.assertEqual(stack.m3_entitlement_policy(platform), policy)
            self.assertEqual(stack.m3_entitlement_policy()["tiers"]["member"]["pools"]["chemistry_small"], 50)
            for change in ({"chemistry_small": 201}, {"chemistry_small": 200, "generation": 200}):
                pools.update(change)
                file.write_text(json.dumps(policy))
                with self.assertRaises(ValueError):
                    stack.m3_entitlement_policy(platform)

    def test_rf_top_up_accepts_only_the_pinned_station_limits(self):
        with TemporaryDirectory() as tmp:
            platform = Path(tmp)
            path = platform / "policy.json"
            policy = stack.m3_entitlement_policy()
            policy["version"] = "capacity20-deepseek-direct-1215-rf-v2"
            policy["tiers"]["member"]["pools"]["chemistry_small"] = 256
            policy["operation_max_rows"] = 320
            path.write_text(json.dumps(policy))
            path.chmod(0o600)
            self.assertEqual(stack.m3_entitlement_policy(platform), policy)
            for change in ({"operation_max_rows": 321}, {"operation_max_rows": 320.0},
                           {"version": "unrelated-v2"}, {"active_operations_per_owner": 999}):
                path.write_text(json.dumps({**policy, **change}))
                with self.assertRaises(ValueError):
                    stack.m3_entitlement_policy(platform)
            policy["tiers"]["member"]["pools"]["chemistry_small"] = 257
            path.write_text(json.dumps(policy))
            with self.assertRaises(ValueError):
                stack.m3_entitlement_policy(platform)

    def test_connection_limit_is_opt_in_and_scoped_to_the_complete_twenty_owner_station(self):
        site = Path("/test/platform")
        for value in ("", "0", "1"):
            with self.subTest(value=value), patch.dict(stack.os.environ, {"OPENSCIENCE_M6_PG_CAPACITY_TRIAL": value}):
                self.assertEqual(stack.capacity_trial_pg_connections("deploy-m6", True, site),
                                 160 if value == "1" else None)
                for environment, twenty, platform in (("deploy-m6", True, None), ("deploy-m6", False, site),
                                                       ("local", True, site)):
                    if value == "1":
                        with self.assertRaisesRegex(ValueError, "complete twenty-workspace"):
                            stack.capacity_trial_pg_connections(environment, twenty, platform)
                    else:
                        self.assertIsNone(stack.capacity_trial_pg_connections(environment, twenty, platform))


class DeepSeekCapacityTrialTest(TestCase):
    def test_capacity_and_budget_require_an_explicit_remote_twenty_owner_site(self):
        self.assertIsNone(stack.deepseek_capacity(SimpleNamespace()))
        with self.assertRaisesRegex(ValueError, "budget requires"):
            stack.deepseek_capacity(SimpleNamespace(m4_deepseek_daily_budget=262144))
        with TemporaryDirectory() as root:
            directory = Path(root).resolve()
            valid = dict(m4_deepseek_capacity_dir=directory, m4_deepseek_daily_budget=262144,
                         environment="deploy-m6", capacity_twenty=True, platform_dir=directory,
                         m4=True, m4_deepseek_config=directory / "credential", verify_retries=False)
            path = directory / "streams"
            path.write_text("20\n")
            path.chmod(0o600)
            self.assertEqual(stack.deepseek_capacity(SimpleNamespace(**valid)), path)
            for key, value in (("capacity_twenty", False), ("platform_dir", None), ("m4", False),
                               ("m4_deepseek_config", None), ("environment", "dev-m1"), ("verify_retries", True)):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "twenty-workspace"):
                    stack.deepseek_capacity(SimpleNamespace(**{**valid, key:value}))
            directory.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "0700"):
                stack.deepseek_capacity(SimpleNamespace(**valid))
            directory.chmod(0o700)
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "0600"):
                stack.deepseek_capacity(SimpleNamespace(**valid))
            path.chmod(0o600)
            path.write_text("31")
            with self.assertRaisesRegex(ValueError, "streams"):
                stack.deepseek_capacity(SimpleNamespace(**valid))


class LocalInstructTrialTest(TestCase):
    def test_only_the_pinned_release_and_one_explicit_gpu_can_join_the_local_queue(self):
        gpu = "GPU-12345678-1234-1234-1234-123456789abc"
        with TemporaryDirectory() as tmp:
            weights = Path(tmp)
            manifest = weights / "asset_manifest.json"
            manifest.write_bytes((stack.ROOT / "ops/openscience-m4-dev/qwen2.5-7b-instruct.manifest.json").read_bytes())
            placement = {"cpus": "0", "numa": 0, "threads": 1}
            args = stack.instruct_gpu_options(gpu, placement, weights)
            self.assertEqual(args[0:2], ["--gpus", "device=" + gpu])
            for setting in ("NVIDIA_VISIBLE_DEVICES=" + gpu, "NVIDIA_DRIVER_CAPABILITIES=compute,utility",
                            "CUDA_VISIBLE_DEVICES=0", "M4_LOCAL_MODEL=qwen2.5-7b-instruct"):
                self.assertIn(setting, args)
            for device, cpus in (("all", placement), (gpu + "," + gpu, placement), (gpu, None)):
                with self.subTest(device=device, cpus=cpus), self.assertRaisesRegex(ValueError, "one full NVIDIA"):
                    stack.instruct_gpu_options(device, cpus, weights)
            manifest.write_text("{}")
            with self.assertRaisesRegex(ValueError, "pinned local release"):
                stack.instruct_gpu_options(gpu, placement, weights)

    def test_workspace_selects_the_same_instruct_release_for_chat_responses_and_titles(self):
        model_id = stack.INSTRUCT_MODEL
        settings = stack.runpy.run_path(str(stack.ROOT / "ops/openscience-m3-dev/workspace.py"))["model_settings"]
        config = settings(model_id=model_id, queued_model=True)
        self.assertEqual(config["model"], "m4local/" + model_id)
        self.assertEqual(config["small_model"], config["model"])
        for name in ("m4local", "m4local-responses"):
            models = config["provider"][name]["models"]
            self.assertEqual(list(models), [model_id])
            self.assertEqual(models[model_id]["limit"], {"context": 16384, "output": 256})
        self.assertEqual(settings()["model"], "m4local/qwen2.5-7b")


class WorkspaceShutdownTest(TestCase):
    def test_temporary_busy_user_does_not_block_other_users(self):
        attempts = []
        def recycle(user):
            attempts.append(user)
            if len(attempts) == 1:
                return {"volume": user, "state": "running", "reason": "busy"}
            return {"volume": user, "state": "recycled"}
        with patch.object(stack.time, "sleep"):
            stack.recycle_workspaces({"A": "A", "B": "B"}, recycle)
        self.assertEqual(attempts, ["A", "B", "A"])

    def test_expired_shutdown_grace_reports_remaining_workspace(self):
        attempts = []
        def recycle(user):
            attempts.append(user)
            if user == "A":
                return {"volume": user, "state": "running", "reason": "pending_input"}
            return {"volume": user, "state": "recycled"}
        with self.assertRaisesRegex(RuntimeError, "same configuration \\(A: pending_input"):
            stack.recycle_workspaces({"A": "A", "B": "B"}, recycle, grace_seconds=0)
        self.assertEqual(attempts, ["A", "B"])

    def test_shutdown_recycles_owners_left_with_only_a_companion(self):
        retained = {"a": {"state": "fixture_only", "volume": "va"}, "b": {"state": "running", "volume": "vb"},
                    "c": {"state": "recycled", "volume": "vc"}}
        self.assertEqual(stack.shutdown_targets(retained, False), {"a": "va", "c": "vc"})
        self.assertEqual(stack.shutdown_targets(retained, True), {"a": "va", "b": "vb", "c": "vc"})

    def test_same_template_reopens_exact_mounts_after_old_transport_disappears(self):
        args = SimpleNamespace(m3_gateway_image="image", m3_adapters=False, m4=False, registry=Path("registry"), verify_retries=False)
        def prepare(code, registry, adapters, m4, verify_retries):
            code.mkdir()
            (code / "config.json").write_text(json.dumps([adapters, m4]))
        with TemporaryDirectory() as root, patch.object(stack.runpy, "run_path", return_value={"prepare": prepare}):
            state = Path(root)
            with TemporaryDirectory() as first:
                overlay = stack.workspace_overlay(args, state, Path(first))
                self.assertEqual((Path(first) / "m3").resolve(), overlay)
            self.assertTrue((overlay / "code/config.json").is_file())
            with TemporaryDirectory() as second:
                self.assertEqual(stack.workspace_overlay(args, state, Path(second)), overlay)
            row = {"state": "running", "workspace": "test", "container_id": "original"}
            mounts = json.dumps([{"Destination": "/m3-code", "Source": str(overlay / "code")},
                                 {"Destination": "/m3-peer", "Source": str(overlay / "test")}])
            with patch.object(stack, "run", return_value=mounts), TemporaryDirectory() as third:
                self.assertTrue(stack.attachment_matches(row, overlay))
                args.m4 = True
                changed = stack.workspace_overlay(args, state, Path(third))
                self.assertFalse(stack.attachment_matches(row, changed))
                self.assertFalse(stack.attachment_matches(row, None))


class QuotaFilesTest(TestCase):
    def bindings(self):
        return [
            {"environment": "dev-m1", "user_id": "test-user-" + who, "uid": uid,
             "storage_backend": "nfs-ext4-user-quota",
             "quota": {"uid": uid, "accounting": True, "enforced": True, "hard_bytes": 2_000_000_000}}
            for who, uid in (("a", 101), ("b", 102))
        ]

    def test_native_router_requires_both_owners_and_enforced_decimal_limit(self):
        stack.require_quota_workspaces(self.bindings())
        for group, field, value in (
            ("binding", "environment", "other"),
            ("binding", "user_id", "test-user-a"),
            ("binding", "storage_backend", "ext4-user-quota"),
            ("quota", "uid", 101),
            ("quota", "enforced", False),
            ("quota", "accounting", False),
            ("quota", "hard_bytes", 2 * 1024 ** 3),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(RuntimeError):
                rows = self.bindings()
                (rows[1] if group == "binding" else rows[1]["quota"])[field] = value
                stack.require_quota_workspaces(rows)
        with self.assertRaises(RuntimeError):
            stack.require_quota_workspaces(self.bindings()[:1])

    def test_quota_image_switch_preserves_legacy_mounts_and_checks_each_candidate(self):
        files = manager.pilot_module("quota_web_files")
        original, candidate, incompatible = ("sha256:" + ch * 64 for ch in "abc")
        raw = b"fixture source"
        digest = hashlib.sha256(raw).hexdigest()
        patched = hashlib.sha256(b"fixture source patched").hexdigest()
        def extract(args):
            return b"changed" if args[-2] == incompatible else raw

        with TemporaryDirectory() as tmp, patch.object(files.subprocess, "check_output", side_effect=extract) as docker, \
                patch.object(files, "patch", side_effect=lambda name, text: text + " patched"), \
                patch.object(files, "ORIGINAL", {"index.ts": digest, "file.ts": digest}), \
                patch.object(files, "PATCHED", {"index.ts": patched, "file.ts": patched}):
            root = Path(tmp)
            files.prepare(root, original)
            legacy = root / "quota-web-code"
            files.overlay_path(root, original).rename(legacy)
            old = files.mounts(root, original)
            new = files.prepare(root, candidate)
            self.assertNotEqual(old, new)
            self.assertEqual(files.prepare(root, original), old)
            self.assertEqual(files.mounts(root, candidate), new)
            self.assertEqual(docker.call_count, 4)
            with self.assertRaisesRegex(ValueError, "Unexpected November source"):
                files.prepare(root, incompatible)
            self.assertFalse(files.overlay_path(root, incompatible).exists())
            self.assertEqual(files.mounts(root, original), old)
            marker = files.overlay_path(root, candidate) / "image-id"
            marker.unlink()
            marker.symlink_to(legacy / "image-id")
            with self.assertRaisesRegex(ValueError, "image marker"):
                files.mounts(root, candidate)

    def test_scoped_upgrade_requires_the_reviewed_runtime(self):
        scoped = stack.runpy.run_path(str(stack.ROOT / "ops/openscience-m3-dev/workspace.py"))
        image = "sha256:" + "a" * 64
        original = {"Architecture": "amd64", "Os": "linux", "RootFS": {"Layers": ["original"]},
                    "Config": {"Entrypoint": None, "Labels": {}}}
        candidate = {**original, "Config": {**original["Config"], "Labels": {"build": "candidate"}}}
        def check(inspected):
            with patch.object(stack.subprocess, "check_output", return_value=json.dumps([original, inspected])):
                scoped["reviewed_image"](image)

        check(candidate)
        for bad in ({**candidate, "RootFS": {"Layers": ["modified"]}},
                    {**candidate, "Config": {**candidate["Config"], "Entrypoint": ["changed"]}}):
            with self.assertRaisesRegex(ValueError, "explicitly reviewed"):
                check(bad)

    def test_combined_retry_drill_uses_local_titles_and_keeps_the_real_primary(self):
        scoped = stack.runpy.run_path(str(stack.ROOT / "ops/openscience-m3-dev/workspace.py"))
        normal = scoped["model_settings"]()
        self.assertEqual(normal["small_model"], normal["model"])
        self.assertNotIn("m0fixture", normal["provider"])
        fixture = {"options": {"baseURL": "http://127.0.0.1:18080/v1"}}
        drill = scoped["model_settings"](fixture)
        self.assertEqual(drill["small_model"], "m0fixture/m0")
        self.assertEqual(drill["model"], normal["model"])
        self.assertEqual(drill["provider"], {**normal["provider"], "m0fixture": fixture})


class CandidateSiteRestartTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.registry = manager.Registry(self.root)
        self.deployment = uuid4().hex
        self.members, rows, pins, owners, endpoints, media = [], {}, {}, {}, {}, {}
        uuids = []
        for offset, role in enumerate("ab"):
            user, workspace, uid, fs = str(uuid4()), uuid4().hex, 215000 + offset, str(uuid4())
            key, slot = "deploy-m6/" + user, "src-" + role
            owners[role] = dict(environment="deploy-m6", user_id=user, workspace=workspace, uid=uid, gid=uid)
            self.members.append(dict(user_id=user, workspace_user_id=user, username="member-" + role))
            rows[key] = dict(manager.new_row(workspace, uid, generation=2), initialized=True)
            pins[key] = dict(environment="deploy-m6", user_id=user, workspace=workspace, uid=uid,
                             mount="/mnt/openscience-m5-quota/" + slot, generation=1, filesystem_uuid=fs)
            endpoints[key] = dict(run_id="a" * 12, slot=slot, volume="nexpoly-m5-" + "a" * 12 + "-" + slot)
            media[key] = {}
            uuids.append(fs)
        self.registry.data = dict(format=4, deployment=self.deployment, workspaces=rows, quota_storage=pins,
                                  host_media=media, candidate_owners=owners, nfs_endpoints=endpoints,
                                  image="workspace-image", template_version=manager.VERSION)
        nfs = manager.pilot_module("quota_nfs")
        self.registry.data["native_claim"] = nfs.claim_record("src", *nfs.ownership(self.registry), *uuids)
        self.registry.save()
        self.a, self.b = self.registry.bindings()

    def snapshot(self, attest=False):
        return stack.deployment_workspaces(self.root, self.deployment, self.members, attest_storage=attest)

    def test_resume_defers_offline_quota_but_keeps_user_access_and_recycle_checks(self):
        def quota(ws):
            if ws.user == self.a.user:
                raise manager.Problem("A quota unavailable")
            return dict(uid=ws.row["uid"], enforced=True, accounting=True, hard_bytes=2_000_000_000)

        def resource(ws, role):
            return {"state": "exited", "id": "backend-a"} if ws.user == self.a.user and role == "backend" else None

        with (patch.object(manager.Workspace, "quota_status", autospec=True, side_effect=quota) as attest,
              patch.object(manager.Workspace, "resource", resource),
              patch.object(manager.Registry, "resident_roles", return_value={(self.a.row["id"], "backend")}),
              patch.object(manager.Workspace, "remove_pair") as remove):
            rows = {row["user_id"]: row for row in self.snapshot()}
            self.assertEqual(rows[self.a.user]["state"], "exited")
            self.assertEqual(rows[self.b.user]["state"], "recycled")
            self.assertNotIn("quota", rows[self.a.user])
            attest.assert_not_called()
            with self.assertRaisesRegex(manager.Problem, "A quota unavailable"):
                self.snapshot(attest=True)
            with self.assertRaisesRegex(manager.Problem, "A quota unavailable"):
                self.a.drain("recycle")
            with self.assertRaisesRegex(manager.Problem, "A quota unavailable"):
                self.a.state()
            self.assertEqual(self.b.state()["quota"]["uid"], self.b.row["uid"])
            remove.assert_not_called()

    def test_ten_site_can_start_supervisor_before_watermark_registration(self):
        roles = "abcdefghijk"
        members = [dict(user_id=user, workspace_user_id=user, username="capacity-ten-" + role)
                   for role, user in zip(roles, (str(uuid4()) for _ in roles))]
        members_file = self.root / "members.json"
        members_file.write_text(json.dumps({"environment": "deploy-m6", "members": members}))
        keys = {"deploy-m6/" + m["user_id"] for m in members}
        media = {key: {"device": "259:0"} for key in keys}
        data = dict(max_active=10, candidate_owners=dict.fromkeys(roles), capacity=manager.TEN_CAPACITY,
                    host_media=media, nfs_endpoints=dict.fromkeys(keys))
        args = SimpleNamespace(environment="deploy-m6", capacity_ten=True, candidate_members=members_file,
                               registry=self.root, verify_retries=False, verify=None)
        with (patch.object(stack, "local_engine"), patch.object(stack.shutil, "which", return_value="node"),
              patch.object(stack, "run", return_value="22.12.0"),
              patch.object(stack.pilot_module("quota_nfs"), "host_free_mib", return_value=60000) as pin,
              patch.object(stack, "check_ten_host_headroom", side_effect=RuntimeError("host preflight reached"))):
            for fmt in (4, 5):
                with self.subTest(fmt=fmt):
                    self.registry.file.write_text(json.dumps(dict(data, format=fmt)))
                    with self.assertRaisesRegex(RuntimeError, "host preflight reached"):
                        stack.run_stack(args, None)
            self.assertEqual(pin.call_count, 22)
            for invalid in (dict(data, format=6), dict(data, format=4, nfs_endpoints={})):
                self.registry.file.write_text(json.dumps(invalid))
                with self.assertRaisesRegex(ValueError, "registered quota NFS media"):
                    stack.run_stack(args, None)
            self.assertEqual(pin.call_count, 22)

    def test_first_setup_and_verify_remain_strict_after_identity_check(self):
        site = self.root / "site"
        site.mkdir(mode=0o700)
        members_file = self.root / "members.json"
        members_file.write_text(json.dumps(dict(environment="deploy-m6", members=self.members)))
        args = SimpleNamespace(environment="deploy-m6", registry=self.root, candidate_members=members_file,
                               state_dir=site, verify=None, verify_retries=False, m5_quota_files=True,
                               m3_adapters=False, m3_gateway_image="image", m4=False)
        identity = dict(environment="deploy-m6", registry_deployment=self.deployment,
                        members_sha256=hashlib.sha256(json.dumps(self.members, sort_keys=True).encode()).hexdigest())
        with (patch.object(stack, "local_engine"), patch.object(stack.shutil, "which", return_value="node"),
              patch.object(stack, "run", return_value="22.12.0"),
              patch.object(stack, "deployment_workspaces", side_effect=RuntimeError("end of preflight")) as preflight):
            for mode in ("first", "incomplete enrollment", "resume", "verify", "lost deployment", "different owner list"):
                if mode == "incomplete enrollment":
                    (site / "deployment").write_text(uuid4().hex)
                    (site / "candidate.json").write_text(json.dumps(dict(identity, authority_initializing=True)))
                if mode == "resume":
                    (site / "candidate.json").write_text(json.dumps(identity))
                if mode == "verify":
                    args.verify = self.root / "verification.json"
                if mode == "lost deployment":
                    (site / "deployment").unlink()
                    with self.assertRaisesRegex(ValueError, "identifier is missing"), ExitStack() as cleanup:
                        stack.run_stack(args, cleanup)
                    self.assertFalse((site / "deployment").exists())
                    preflight.assert_not_called()
                elif mode == "different owner list":
                    (site / "candidate.json").write_text(json.dumps(dict(identity, members_sha256="other")))
                    with self.assertRaisesRegex(ValueError, "different candidate"), ExitStack() as cleanup:
                        stack.run_stack(args, cleanup)
                    preflight.assert_not_called()
                else:
                    with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, "end of preflight"), ExitStack() as cleanup:
                        stack.run_stack(args, cleanup)
                    preflight.assert_called_once_with(self.root, self.deployment, self.members, attest_storage=mode != "resume")
                preflight.reset_mock()

    def test_enrolled_site_cannot_create_a_missing_volume_cluster_or_database(self):
        site = self.root / "site"
        site.mkdir(mode=0o700)
        deployment = uuid4().hex
        (site / "deployment").write_text(deployment)
        (site / "ui").mkdir()
        identity = dict(environment="deploy-m6", registry_deployment=self.deployment,
                        members_sha256=hashlib.sha256(json.dumps(self.members, sort_keys=True).encode()).hexdigest())
        (site / "candidate.json").write_text(json.dumps(identity))
        members = self.root / "members.json"
        members.write_text(json.dumps(dict(environment="deploy-m6", members=self.members)))
        args = SimpleNamespace(environment="deploy-m6", registry=self.root, candidate_members=members,
                               state_dir=site, verify=None, verify_retries=False, m5_quota_files=True,
                               m3_adapters=False, m3_gateway_image="image", m4=False)
        real_run = subprocess.run
        for missing in ("volume", "cluster", "database"):
            def run(*command, **kwargs):
                if command[:1] == ("node",):
                    return "22.12.0"
                if command[:3] == ("docker", "volume", "inspect"):
                    self.assertEqual(command[-1], "nexpoly-m2-auth-" + deployment)
                    if missing == "volume":
                        raise RuntimeError("volume missing")
                    return deployment + " local null"
                if command[:1] == ("psql",):
                    return ""  # Dedicated DB absent.
                self.fail(command)

            def postgres(_cleanup, *argv):
                if missing == "cluster":
                    # Exercise the actual entrypoint guard on an empty private PGDATA.
                    shell = argv[argv.index("--entrypoint") + 1]
                    child = real_run([shell, *argv[argv.index(stack.PG_IMAGE) + 1:]],
                                     env={"PGDATA": str(site), "PATH": "/nonexistent"}, capture_output=True)
                    self.assertEqual(child.returncode, 1)
                    raise RuntimeError("cluster missing")
                return "candidate-pg"

            with (self.subTest(missing=missing), patch.object(stack, "local_engine"),
                  patch.object(stack.shutil, "which", return_value="node"), patch.object(stack, "run", side_effect=run),
                  patch.object(stack.socket, "socket"), patch.object(stack, "deployment_workspaces"),
                  patch.object(stack, "container", side_effect=postgres), patch.object(stack, "wait"),
                  patch.object(stack.subprocess, "run") as spawn, ExitStack() as cleanup):
                with self.assertRaisesRegex(RuntimeError, missing):
                    stack.run_stack(args, cleanup)
                # A missing authority cannot reach createdb, schema bootstrap or owner seeding.
                self.assertTrue(all(call.args[0][0] == "openssl" for call in spawn.call_args_list))

    def test_residual_companion_must_belong_to_current_overlay_and_census(self):
        overlay = self.root / "overlay"
        def resource(ws, role):
            return {"state": "running", "id": "only-fixture"} if ws.user == self.a.user and role == "fixture" else None

        with (patch.object(manager.Workspace, "resource", resource),
              patch.object(manager.Registry, "resident_roles", return_value={(self.a.row["id"], "fixture")}) as census):
            row = next(row for row in self.snapshot() if row["user_id"] == self.a.user)
            self.assertEqual(row["state"], "fixture_only")
            for src, expected in ((str(overlay / "code/model.py"), True), ("/old/code/model.py", False)):
                with self.subTest(src=src), patch.object(stack, "run", return_value=json.dumps([
                    {"Destination": "/m3-model.py", "Source": src}])):
                    self.assertEqual(stack.attachment_matches(row, overlay), expected)
            census.return_value = {(self.a.row["id"], "fixture"), (self.b.row["id"], "backend")}
            with self.assertRaisesRegex(RuntimeError, "outside the registered pairs"):
                self.snapshot()

    def test_shutdown_waits_for_a_paused_residual_companion(self):
        fixture = {"state": "paused", "id": "only-fixture"}
        resources = {"fixture": fixture}
        targets = {self.a.user: self.a.volume}

        def recycle(user):
            self.assertEqual(user, self.a.user)
            return self.a.drain("recycle")

        def docker(*args):
            if args[:2] == ("container", "inspect"):
                return "[]"
            if args == ("stop", "--time", "10", fixture["id"]):
                fixture["state"] = "exited"
            elif args == ("rm", fixture["id"]):
                del resources["fixture"]
            else:
                self.fail(args)

        with (patch.object(self.a, "resource", side_effect=resources.get),
              patch.object(self.a, "quota_status", return_value={"hard_bytes": 2_000_000_000}),
              patch.object(self.a, "m3_root", return_value=None),
              patch.object(manager, "docker", side_effect=docker) as engine):
            with self.assertRaisesRegex(RuntimeError, self.a.user + ": activity_unknown"):
                stack.recycle_workspaces(targets, recycle, grace_seconds=0)
            engine.assert_not_called()
            self.assertEqual(resources["fixture"]["state"], "paused")

            with patch.object(stack.time, "sleep", side_effect=lambda _: fixture.update(state="running")) as retry:
                stack.recycle_workspaces(targets, recycle)
            retry.assert_called_once()
            self.assertNotIn("fixture", resources)

    def test_resume_rejects_swapped_volumes_and_unverifiable_containers(self):
        with patch.object(manager.Workspace, "resource", side_effect=manager.Problem("conflicting generation")), \
                self.assertRaisesRegex(manager.Problem, "conflicting generation"):
            self.snapshot()
        self.registry.data["nfs_endpoints"]["deploy-m6/" + self.a.user]["volume"] = self.b.volume
        self.registry.save()
        with patch.object(manager.Workspace, "resource", return_value=None), self.assertRaisesRegex(ValueError, "NFS slot"):
            self.snapshot()


if __name__ == "__main__":
    main()
