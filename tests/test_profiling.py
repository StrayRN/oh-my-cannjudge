"""Offline tests for `submit --elf-gate` integration and the 5 standalone Ascend 910B4 scripts."""

import contextlib
import io
import json
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))
import ohmycannjudge_cli as cli
from omcj import profiling
from omcj.accounts import AccountManager
from omcj.client import CANNJudgeClient


def _seed_account(home: Path, alias: str = "main"):
    mgr = AccountManager(home=home)
    c = CANNJudgeClient()
    c.user_id = f"uid-{alias}"
    c.user_info = {"_id": c.user_id, "nickname": f"Nick_{alias}"}
    c.logged_in_at = time.time()
    c.session.cookies.set("sid", f"tok-{alias}", domain="cannjudge.cn", path="/api")
    mgr.register_login(alias, c, f"{alias}@test.com")
    return mgr


class FakeSubmitClient(CANNJudgeClient):
    def __init__(self, session_file=None):
        super().__init__(session_file=session_file)
        self.submit_calls = 0

    def get_problem(self, problem_id):
        return {"_id": problem_id, "title": "AddOp", "code_template": "npu_kernel_dev"}

    def get_template(self, problem_id):
        return {
            "data": {
                "files": [
                    {"path": "kernel.asc", "content": "// stub", "editable": True},
                    {"path": "main.asc", "content": "// framework\n", "editable": False},
                ]
            }
        }

    def submit_payload(self, payload):
        self.submit_calls += 1
        return "sub-after-elf"

    def wait_for_result(self, submission_id, max_wait=120, interval=3):
        return {"status": "Pass", "result": [{"testcase_status": "Pass", "time": 2.0, "precision_ratio": 1.0}]}


class ProfilingIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "omcj-home"
        self.proj = self.root / "op_proj"
        self.proj.mkdir()
        (self.proj / "kernel.asc").write_text("// real kernel\n", encoding="utf-8")
        (self.proj / "main.asc").write_text("// framework\n", encoding="utf-8")

    def run_cli(self, *args):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["ohmycannjudge_cli.py", "--home", str(self.home), *args]), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main()
        return code, buf.getvalue()

    def test_elf_gate_self_test_auto_discovery_and_submit_block(self):
        elf_mod = profiling.load_elf_gate()
        self.assertEqual(elf_mod.self_test(), 0)

        bdir = self.proj / "build" / "ascend910b"
        bdir.mkdir(parents=True)
        old_o = bdir / "old_ascend910b.o"
        new_o = bdir / "new_ascend910b.o"
        old_o.write_bytes(b"ELF-OLD")
        time.sleep(0.02)
        new_o.write_bytes(b"ELF-NEW")
        # Default all_objects=True returns all matching .o sorted newest first
        self.assertEqual(profiling.find_ascend_objects(self.proj), [new_o.resolve(), old_o.resolve()])
        self.assertEqual(profiling.find_ascend_objects(self.proj, all_objects=False), [new_o.resolve()])

        fail_report = {
            "object": str(new_o),
            "file_size_kb": 10.0,
            "status": "FAIL",
            "text_size_kb": 8.0,
            "text_align": 128,
            "rodata_bytes": 0,
            "func_count": 1,
            "relocs": {"g_sysWorkspaceReserved": 0, "g_opSystemRunCfg": 0, "g_vecTPipePtr": 0, "rodata_refs": 0},
            "fails": [".text alignment Al=128 (MUST be <=4)"],
            "warns": [],
            "top_symbols": [],
            "disasm_note": None,
            "disasm_counts": {},
        }
        with patch.object(elf_mod, "audit_obj", return_value=fail_report):
            # 1. `submit --elf-gate` intercepts BEFORE submitting and BEFORE starting 183s CD
            mgr = _seed_account(self.home, "main")
            with patch.object(cli.AccountManager, "get_client", side_effect=AssertionError("must not submit on ELF FAIL")):
                code_s, out_s = self.run_cli(
                    "submit", "--problem-id", "prob-1", "--project-dir", str(self.proj), "--elf-gate"
                )
            self.assertEqual(code_s, 1)
            self.assertIn("183s", out_s)
            self.assertIsNone(mgr.get_account("main").last_submit_at)

            # 2. `--dry-run --elf-gate` returns exit code 1 with elfGate report
            fake_c = FakeSubmitClient(mgr.paths.session_file("main"))
            fake_c.load_session()
            with patch.object(cli.AccountManager, "get_client", return_value=fake_c):
                code_d, out_d = self.run_cli(
                    "submit", "--problem-id", "prob-1", "--project-dir", str(self.proj), "--dry-run", "--elf-gate"
                )
            self.assertEqual(code_d, 1)
            self.assertEqual(json.loads(out_d)["elfGate"]["status"], "FAIL")

            # 3. `--force-elf` overrides FAIL and proceeds
            with patch.object(cli.AccountManager, "get_client", return_value=fake_c):
                code_f, out_f = self.run_cli(
                    "submit",
                    "--problem-id",
                    "prob-1",
                    "--project-dir",
                    str(self.proj),
                    "--elf-gate",
                    "--force-elf",
                    "--no-rank",
                )
            self.assertEqual(code_f, 0, out_f)
            self.assertEqual(fake_c.submit_calls, 1)

    def test_elf_gate_detects_stale_object_and_audits_all_objects(self):
        elf_mod = profiling.load_elf_gate()
        bdir = self.proj / "build" / "ascend910b"
        bdir.mkdir(parents=True)
        o1 = bdir / "k1_ascend910b.o"
        o2 = bdir / "k2_ascend910b.o"
        o1.write_bytes(b"ELF-1")
        o2.write_bytes(b"ELF-2")
        time.sleep(0.02)
        # Touch source AFTER compiling .o -> triggers STALE
        (self.proj / "kernel.asc").write_text("// edited after build\n", encoding="utf-8")

        def fake_audit(path, l1i_warn_kb=14.0, disasm=False):
            return {
                "object": str(path),
                "file_size_kb": 4.0,
                "status": "PASS",
                "text_size_kb": 2.0,
                "text_align": 4,
                "rodata_bytes": 0,
                "func_count": 1,
                "relocs": {"g_sysWorkspaceReserved": 0, "g_opSystemRunCfg": 0, "g_vecTPipePtr": 0, "rodata_refs": 0},
                "fails": [],
                "warns": [],
                "top_symbols": [],
                "disasm_note": None,
                "disasm_counts": {},
            }

        with patch.object(elf_mod, "audit_obj", side_effect=fake_audit):
            rep = profiling.run_elf_audit(self.proj)
            self.assertEqual(rep["object_count"], 2)
            self.assertEqual(rep["status"], "STALE")
            self.assertTrue(rep["stale"])
            self.assertTrue(all(o["stale"] for o in rep["objects"]))

            # `submit --elf-gate` blocks STALE without burning cooldown; `--force-elf` overrides
            mgr = _seed_account(self.home, "main")
            with patch.object(cli.AccountManager, "get_client", side_effect=AssertionError("must not submit on STALE")):
                code_st, out_st = self.run_cli(
                    "submit", "--problem-id", "prob-1", "--project-dir", str(self.proj), "--elf-gate"
                )
            self.assertEqual(code_st, 1)
            self.assertIn("STALE", out_st)
            self.assertIsNone(mgr.get_account("main").last_submit_at)

            fake_c = FakeSubmitClient(mgr.paths.session_file("main"))
            fake_c.load_session()
            with patch.object(cli.AccountManager, "get_client", return_value=fake_c):
                code_force, out_force = self.run_cli(
                    "submit", "--problem-id", "prob-1", "--project-dir", str(self.proj), "--elf-gate", "--force-elf", "--no-rank"
                )
            self.assertEqual(code_force, 0, out_force)
            self.assertEqual(fake_c.submit_calls, 1)

        # Fresh .o files: newest passes, second .o fails -> multi-object audit catches the failure
        time.sleep(0.02)
        o1.write_bytes(b"ELF-1-FRESH")
        time.sleep(0.02)
        o2.write_bytes(b"ELF-2-FRESH")

        def mixed_audit(path, l1i_warn_kb=14.0, disasm=False):
            res = fake_audit(path, l1i_warn_kb=l1i_warn_kb, disasm=disasm)
            if Path(path).name == "k1_ascend910b.o":
                res["status"] = "FAIL"
                res["fails"] = [".text alignment Al=128 (MUST be <=4)"]
            return res

        with patch.object(elf_mod, "audit_obj", side_effect=mixed_audit):
            rep_mix = profiling.run_elf_audit(self.proj)
            self.assertEqual(rep_mix["object_count"], 2)
            self.assertFalse(rep_mix["stale"])
            self.assertEqual(rep_mix["status"], "FAIL")
            self.assertEqual(len(rep_mix["fails"]), 1)
            self.assertIn("k1_ascend910b.o", rep_mix["fails"][0])

    def test_standalone_skill_scripts_run_directly(self):
        skills = PLUGIN_ROOT / "skills"

        # 1. parse_msprof.py
        off_dir = self.root / "prof_off" / "PROF_001" / "mindstudio_profiler_output"
        off_dir.mkdir(parents=True)
        rows = ["Op Name,Task Duration(us)"] + [f"k_v1,{8.0 + (i % 2) * 0.1}" for i in range(20)]
        (off_dir / "op_summary_0.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        ms_json = self.root / "ms.json"
        r = subprocess.run(
            [sys.executable, str(skills / "msprof-basic/scripts/parse_msprof.py"), "--off", str(self.root / "prof_off"), "--prefix", "k_", "--json-out", str(ms_json)],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads(ms_json.read_text(encoding="utf-8"))), 1)

        # 2. parse_msprof_op.py
        opprof = self.root / "op_prof" / "OPPROF_2026_abc"
        opprof.mkdir(parents=True)
        (opprof / "Memory.csv").write_text("Op Name,GM Read Bytes,GM Write Bytes\nMyOp,1000,1000\n", encoding="utf-8")
        op_json = self.root / "op.json"
        r = subprocess.run(
            [sys.executable, str(skills / "msprof-op-device/scripts/parse_msprof_op.py"), str(self.root / "op_prof"), "--theo-bytes", "1000", "--json-out", str(op_json)],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertAlmostEqual(json.loads(op_json.read_text(encoding="utf-8"))["gm_traffic_amplification"], 2.0, places=3)

        # 3. trace_to_gantt.py
        sim_dir = self.root / "sim_c0" / "OPPROF_2026" / "simulator"
        sim_dir.mkdir(parents=True)
        (sim_dir / "trace.json").write_text(
            json.dumps({"traceEvents": [{"ph": "X", "pid": "core0.veccore0", "tid": "VECTOR", "ts": 10.0, "dur": 2.0, "name": "VADD", "args": {}}]}),
            encoding="utf-8",
        )
        vis_out = self.root / "vis_out"
        r = subprocess.run(
            [sys.executable, str(skills / "msprof-op-simulator/scripts/trace_to_gantt.py"), str(self.root / "sim_c0"), "--out", str(vis_out)],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((vis_out / "index.html").is_file())

        # 4. parse_sys_cnt.py (binary + html)
        bin_file = self.root / "sys.bin"
        bin_file.write_bytes(struct.pack("<9Q", 1000, 1500, 500, 1025, 1600, 575, 0, 0, 0))
        sc_html = self.root / "cores.html"
        r = subprocess.run(
            [sys.executable, str(skills / "get-sys-cnt/scripts/parse_sys_cnt.py"), str(bin_file), "--binary", "--html", str(sc_html)],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(sc_html.is_file())

        # 5. parse_aicore_error.py (--self-test + real plog directory scan)
        aic_script = str(skills / "elf-inspect/scripts/parse_aicore_error.py")
        r_st = subprocess.run([sys.executable, aic_script, "--self-test"], capture_output=True, text=True)
        self.assertEqual(r_st.returncode, 0, r_st.stderr)
        plog_dir = self.root / "plogs"
        plog_dir.mkdir()
        (plog_dir / "plog-42.log").write_text(
            "[ERROR] RUNTIME(1,a):... Aicore kernel execute failed, device_id=0, stream_id=2, task_id=15, fault kernel_name=Dw_0_mix_aiv, hash=1.\n"
            "[ERROR] RUNTIME(1,a):... there is an exception of aivec error, core id is 10, error code = 0, dump info: pc start: 0x12c041200000, current: 0x12c041200780, vec error info: 0x10000, mte error info: 0x0\n"
            "[ERROR] RUNTIME(1,a):... The extend info: errcode:(0, 0x10000, 0) errorStr: The UB address accessed by the VEC instruction is not aligned.\n",
            encoding="utf-8",
        )
        aic_json = self.root / "aic_err.json"
        r_log = subprocess.run(
            [sys.executable, aic_script, str(plog_dir), "--json-out", str(aic_json)],
            capture_output=True, text=True,
        )
        self.assertEqual(r_log.returncode, 0, r_log.stderr)
        evs = json.loads(aic_json.read_text(encoding="utf-8"))
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["kernel_name"], "Dw_0_mix_aiv")
        self.assertEqual(evs[0]["offset_hex"], "0x780")
        self.assertEqual(evs[0]["core_id"], 10)
        self.assertIn("not aligned", evs[0]["error_str"])
        self.assertTrue(any("32B" in h for h in evs[0]["hints"]))

    def test_elf_gate_dir_scan_2k_span_and_parse_msprof_mix_group_by_shape(self):
        skills = PLUGIN_ROOT / "skills"

        # 1. elf_gate.py: directory expansion + 2K_span & min_icp_pages calculation
        elf_mod = profiling.load_elf_gate()
        sym_txt = (
            "     1: 000000000011a774 10796 FUNC    GLOBAL DEFAULT    2 FPS_2817_mix_aic\n"
            "     2: 000000000011d1a0  3640 FUNC    GLOBAL DEFAULT    2 FPS_2305_mix_aic\n"
        )
        syms = elf_mod.parse_symbols(sym_txt)
        c5 = next(s for s in syms if "2817" in s["name"])
        self.assertEqual(c5["off_2k"], 1908)
        self.assertEqual(c5["span_2k"], 12704)
        self.assertEqual(c5["min_icp_pages"], 7)

        bdir = self.root / "elf_scan" / "ascend910b"
        bdir.mkdir(parents=True)
        (bdir / "foo_tmp_1.o").write_bytes(b"tmp")
        good_o = bdir / "op_ascend910b.o"
        good_o.write_bytes(b"elf")
        self.assertEqual(elf_mod.expand_object_targets([str(self.root / "elf_scan")]), [good_o.resolve()])

        # 2. parse_msprof.py: MIX_AIC_1_2 separate AIC/AIV ICache miss + --group-by-shape + median outlier resistance
        pipe_dir = self.root / "prof_mix" / "PROF_001" / "mindstudio_profiler_output"
        pipe_dir.mkdir(parents=True)
        hdr = (
            "Op Name,Input Shapes,Input Data Types,Block Dim,Task Duration(us),"
            "aic_total_cycles,aic_mac_ratio,aic_fixpipe_ratio,aic_icache_miss_rate,"
            "aiv_total_cycles,aiv_vec_ratio,aiv_icache_miss_rate"
        )
        lines = [hdr]
        # Case A (2x512x512): 1st iter slow (38.0), 5 steady (20.0) + 1 spike (90.0)
        lines.append('FusedPropStep,"2,512,512","FLOAT16",20,38.0,660000,0.10,0.15,0.142,800000,0.40,0.037')
        for _ in range(5):
            lines.append('FusedPropStep,"2,512,512","FLOAT16",20,20.0,640000,0.10,0.15,0.000,720000,0.40,0.000')
        lines.append('FusedPropStep,"2,512,512","FLOAT16",20,90.0,640000,0.10,0.15,0.000,720000,0.40,0.000')
        # Case B (4x512x2048): 6 iters at 55.0
        for _ in range(6):
            lines.append('FusedPropStep,"4,512,2048","FLOAT16",20,55.0,1760000,0.30,0.51,0.015,1800000,0.48,0.011')
        (pipe_dir / "op_summary_0.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

        mix_json = self.root / "mix.json"
        r = subprocess.run(
            [
                sys.executable,
                str(skills / "msprof-basic/scripts/parse_msprof.py"),
                "--pipe", str(self.root / "prof_mix"),
                "--prefix", "FusedPropStep",
                "--group-by-shape",
                "--warmup", "1",
                "--json-out", str(mix_json),
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("AIC cyc", r.stdout)
        self.assertIn("AIC_IC", r.stdout)
        recs = json.loads(mix_json.read_text(encoding="utf-8"))
        self.assertEqual(len(recs), 2)
        c4_rec = recs[0]
        self.assertAlmostEqual(c4_rec["task_dur_first_us"], 38.0, places=2)
        self.assertAlmostEqual(c4_rec["task_dur_primary_us"], 20.0, places=2)  # median ignores 90.0 spike!
        self.assertAlmostEqual(c4_rec["first_aic_icache_miss"], 0.142, places=3)
        self.assertAlmostEqual(c4_rec["first_aiv_icache_miss"], 0.037, places=3)
        self.assertAlmostEqual(c4_rec["eff_freq_ghz"], 1.6, places=2)
        c6_rec = recs[1]
        self.assertAlmostEqual(c6_rec["aic_icache_miss"], 0.015, places=3)
        self.assertAlmostEqual(c6_rec["aiv_icache_miss"], 0.011, places=3)

    def test_elf_subsections_msprof_no_abba_on_group_by_shape_and_syscnt_stride8_multistage(self):
        skills = PLUGIN_ROOT / "skills"

        # 1. elf_gate.py: aggregates .text.* (Al=128) and .rodata.cst8, and print_elf_report shows 2K_span
        elf_mod = profiling.load_elf_gate()
        fake_o = self.root / "subsec_ascend910b.o"
        fake_o.write_bytes(b"ELF")
        sec_out = (
            "  [ 2] .text             PROGBITS 0000000000000000 000080 001000 00 AX 0 0 4\n"
            "  [ 3] .text.hot_kernel  PROGBITS 0000000000000000 001080 000800 00 AX 0 0 128\n"
            "  [ 4] .rodata.cst8      PROGBITS 0000000000000000 001880 000040 00 AM 0 0 8\n"
        )
        sym_out = "     1: 0000000000000774 4096 FUNC    GLOBAL DEFAULT    2 HotKern\n"
        with patch.object(elf_mod, "find_tool", side_effect=["/usr/bin/llvm-readelf", None]), \
                patch.object(elf_mod, "run_cmd", side_effect=[(0, sec_out, ""), (0, sym_out, ""), (0, "", "")]):
            res = elf_mod.audit_obj(fake_o)
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["text_align"], 128)
        self.assertEqual(res["rodata_bytes"], 64)
        self.assertTrue(any(".text.hot_kernel" in f for f in res["fails"]))
        self.assertTrue(any(".rodata.cst8" in w for w in res["warns"]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.print_elf_report({"status": "FAIL", "object_count": 1, "objects": [res]})
        self.assertIn("2K_span=", buf.getvalue())
        self.assertIn("icp>=", buf.getvalue())

        # 2. parse_msprof.py: --group-by-shape --warmup 1 with 25 rows does NOT ABBA-slice, keeps full shape+dtype name, and MIX AIV fallback uses 2*Blk
        pipe_dir = self.root / "prof_25" / "PROF_001" / "mindstudio_profiler_output"
        pipe_dir.mkdir(parents=True)
        hdr = "Op Name,Task Type,Input Shapes,Input Data Types,Block Dim,Task Duration(us),aiv_total_cycles"
        rows_25 = [hdr]
        for i in range(25):
            # 1st warmup=50, 24 steady=10.0; Task Type=MIX_AIC, Blk=20 -> 40 AIVs -> 40*10*1600 = 640000 cycles => 1.6 GHz
            dur = 50.0 if i == 0 else 10.0
            rows_25.append(
                f'FusedPropStep,MIX_AIC,"4,512,2048;1,512,2048","FLOAT16;FLOAT16",20,{dur},640000'
            )
        (pipe_dir / "op_summary_0.csv").write_text("\n".join(rows_25) + "\n", encoding="utf-8")
        ms25_json = self.root / "ms25.json"
        r25 = subprocess.run(
            [
                sys.executable,
                str(skills / "msprof-basic/scripts/parse_msprof.py"),
                "--pipe", str(self.root / "prof_25"),
                "--group-by-shape",
                "--warmup", "1",
                "--json-out", str(ms25_json),
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r25.returncode, 0, r25.stderr)
        rec25 = json.loads(ms25_json.read_text(encoding="utf-8"))[0]
        self.assertEqual(rec25["n_pipe"], 24)  # NOT 10 from accidental ABBA slicing!
        self.assertAlmostEqual(rec25["eff_freq_ghz"], 1.6, places=2)
        self.assertIn("FLOAT16;FLOAT16", r25.stdout)

        # 3. parse_sys_cnt.py: 64B cache-line stride=8 binary dump & multi-stage CSV breakdown
        bin8 = self.root / "sys_stride8.bin"
        bin8.write_bytes(
            struct.pack("<16Q", 1000, 1500, 500, 0, 0, 0, 0, 0, 1020, 1620, 600, 0, 0, 0, 0, 0)
        )
        sc8_json = self.root / "sc8.json"
        r8 = subprocess.run(
            [
                sys.executable,
                str(skills / "get-sys-cnt/scripts/parse_sys_cnt.py"),
                str(bin8),
                "--binary",
                "--stride", "8",
                "--json-out", str(sc8_json),
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(r8.returncode, 0, r8.stderr)
        d8 = json.loads(sc8_json.read_text(encoding="utf-8"))
        self.assertEqual(d8["active_cores"], 2)
        self.assertAlmostEqual(d8["span_us"], 12.4, places=3)

        stage_csv = self.root / "stages.csv"
        stage_csv.write_text(
            "cid,t0,load,compute,end\n0,1000,1100,1400,1500\n1,1010,1110,1460,1560\n",
            encoding="utf-8",
        )
        st_json = self.root / "st.json"
        rst = subprocess.run(
            [
                sys.executable,
                str(skills / "get-sys-cnt/scripts/parse_sys_cnt.py"),
                str(stage_csv),
                "--json-out", str(st_json),
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(rst.returncode, 0, rst.stderr)
        dst = json.loads(st_json.read_text(encoding="utf-8"))
        self.assertEqual(len(dst["stages"]), 3)
        self.assertEqual(dst["stages"][0]["name"], "t0->load")
        self.assertAlmostEqual(dst["stages"][0]["mean_us"], 2.0, places=3)
        self.assertAlmostEqual(dst["stages"][1]["max_us"], 7.0, places=3)


if __name__ == "__main__":
    unittest.main()
