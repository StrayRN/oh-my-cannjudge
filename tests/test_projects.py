"""Offline project transport, dual-mode validation, and captcha protocol tests."""

import io
import json
import os
import sys
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ohmycannjudge_cli import CANNJudgeClient, save_captcha_svg
from omcj.project_files import (
    SINGLE_FILE_MAX_BYTES,
    SINGLE_FILE_WARN_BYTES,
    collect_kernel_files,
    collect_registry_files,
    collect_registry_submission,
    extract_package,
)

SVG_FIXTURE = '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40"><rect width="120" height="40" fill="white"/></svg>'


@pytest.fixture(autouse=True)
def agent_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def template():
    return {
        "data": {
            "files": [
                {"path": "kernel.asc", "content": "// implement", "editable": True},
                {"path": "main.asc", "content": "// framework\n", "editable": False},
                {"path": "CMakeLists.txt", "content": "# build\n", "editable": False},
            ]
        }
    }


def project(root):
    for f in template()["data"]["files"]:
        (root / f["path"]).write_text(f["content"], encoding="utf-8")
    (root / "kernel.asc").write_text("// actual implementation 中文", encoding="utf-8")
    (root / "helper.h").write_text("// helper", encoding="utf-8")
    (root / "notes.txt").write_text("not submitted", encoding="utf-8")


def test_kernel_payload_contains_only_editable_and_allowed_helpers(tmp_path):
    project(tmp_path)
    client = CANNJudgeClient(tmp_path / "session")
    client.user_id = "test-user"
    client.get_problem = Mock(return_value={"code_template": "npu_kernel_dev"})
    client.get_template = Mock(return_value=template())
    payload = client.prepare_submission("problem-id", tmp_path)
    assert {"problemId", "userId", "files"}.issubset(set(payload))
    assert {f["path"] for f in payload["files"]} == {"helper.h", "kernel.asc"}
    assert "中文" in next(f["content"] for f in payload["files"] if f["path"] == "kernel.asc")
    client.session.post = Mock(return_value=Mock(status_code=200, json=lambda: {"data": {"submissionId": "submission-id"}}))
    assert client.submit_payload(payload) == "submission-id"
    sent_json = client.session.post.call_args.kwargs["json"]
    assert set(sent_json) == {"problemId", "userId", "files"}


def test_modified_protected_file_is_rejected(tmp_path):
    project(tmp_path)
    (tmp_path / "main.asc").write_text("// changed", encoding="utf-8")
    with pytest.raises(ValueError, match="只读"):
        collect_kernel_files(tmp_path, template(), "problem-id")


def test_wrong_problem_and_missing_source_are_rejected(tmp_path):
    project(tmp_path)
    manifest = tmp_path / ".cannjudge-project.json"
    manifest.write_text(json.dumps({"problem_id": "different"}))
    with pytest.raises(ValueError, match="题目"):
        collect_kernel_files(tmp_path, template(), "problem-id")
    manifest.unlink()
    (tmp_path / "kernel.asc").unlink()
    with pytest.raises(ValueError, match="根目录"):
        collect_kernel_files(tmp_path, template(), "problem-id")


@pytest.mark.parametrize("path", ["../escape.asc", "/absolute.asc", "C:/absolute.asc", "dir/../../escape.asc"])
def test_archive_traversal_never_writes_files(tmp_path, path):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr(path, "// malicious path")
    with pytest.raises(ValueError):
        extract_package(data.getvalue(), tmp_path)
    assert not (tmp_path / "project").exists()


def test_existing_project_not_overwritten(tmp_path):
    (tmp_path / "project").mkdir()
    with pytest.raises(ValueError, match="覆盖"):
        extract_package(b"", tmp_path)


def test_failed_extraction_leaves_no_partial_project_and_allows_retry(tmp_path):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("good.txt", "good content")
        archive.writestr("bad.txt", "bad content")
    valid = data.getvalue()
    broken = bytearray(valid)
    broken[broken.index(b"bad content")] = ord("X")

    with pytest.raises(zipfile.BadZipFile):
        extract_package(bytes(broken), tmp_path)
    assert list(tmp_path.iterdir()) == []

    assert Path(extract_package(valid, tmp_path)).joinpath("good.txt").read_text() == "good content"
    assert (tmp_path / "project.zip").read_bytes() == valid


def test_ambiguous_registry_files_rejected(tmp_path):
    (tmp_path / "op_kernel").mkdir()
    for p in ("a_tiling.h", "b_tiling.h"):
        (tmp_path / "op_kernel" / p).write_text("// x")
    with pytest.raises(ValueError, match="唯一"):
        collect_registry_files(tmp_path)


def test_url_resolution_preserves_contest_scope(tmp_path):
    client = CANNJudgeClient(tmp_path / "session")
    client._get_json = Mock(
        side_effect=[
            {"_id": "group-id"},
            [{"name": "cann", "_id": "contest-id"}],
            {"_id": "problem-id", "contest_id": "contest-id"},
        ]
    )
    assert client.resolve_problem("https://cannjudge.cn/hc_cann_codelabs/cann/add")["_id"] == "problem-id"
    assert client._get_json.call_args.args[1] == {"contestId": "contest-id"}
    with pytest.raises(ValueError):
        client.resolve_problem("https://elsewhere.test/group/contest/add")


def test_phone_login_uses_current_captcha_protocol(tmp_path):
    client = CANNJudgeClient(tmp_path / "session")
    client.session.post = Mock(return_value=Mock(json=lambda: {"_id": "test-user"}))
    client.login("13800000000", "fake-password", captcha_id="challenge", captcha_code="ABCD")
    assert client.session.post.call_args.kwargs["json"] == {
        "account": "13800000000",
        "loginType": "phone",
        "password": "fake-password",
        "captchaId": "challenge",
        "captchaCode": "ABCD",
    }


@pytest.mark.parametrize("status", ["Pass", "Accepted", "Fail", "Compile Error"])
def test_terminal_status_returns_without_unnecessary_wait(tmp_path, status):
    client = CANNJudgeClient(tmp_path / "session")
    client.get_submission = Mock(return_value={"status": status, "result": []})
    with patch("time.sleep") as sleep:
        assert client.wait_for_result("submission")["status"] == status
        sleep.assert_not_called()
    assert client.get_submission.call_count == 1


@pytest.mark.parametrize(
    "environment,platform,display",
    [
        ({}, "linux", "auto"),
        ({"SSH_CONNECTION": "test", "DISPLAY": ":0"}, "linux", "auto"),
        ({"WAYLAND_DISPLAY": "wayland-0"}, "linux", "file"),
    ],
)
def test_linux_terminal_captcha_file_survives_until_user_input(tmp_path, environment, platform, display):
    client = CANNJudgeClient(tmp_path / "session")
    client.get_captcha = Mock(return_value={"captchaId": "challenge", "image": SVG_FIXTURE})
    client.login = Mock(return_value={"_id": "test-user"})

    def read_code(_prompt):
        images = list(tmp_path.glob("ohmycannjudge-captcha-*.svg"))
        assert len(images) == 1
        assert images[0].read_bytes() == SVG_FIXTURE.encode("utf-8")
        if os.name != "nt":
            assert images[0].stat().st_mode & 0o777 == 0o600
        return "ABCD"

    with patch.dict(os.environ, environment, clear=True), patch("sys.platform", platform), \
            patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=read_code), \
            patch("getpass.getpass", return_value="fake-password"), patch("webbrowser.open") as browser:
        client.login_interactive("test@example.com", captcha=True, captcha_display=display)
    browser.assert_not_called()
    assert len(list(tmp_path.glob("ohmycannjudge-captcha-*.svg"))) == 1


def test_svg_preserves_original_bytes_and_does_not_overwrite(tmp_path):
    first = save_captcha_svg(SVG_FIXTURE)
    second = save_captcha_svg(SVG_FIXTURE)
    assert first != second and first.parent == tmp_path
    assert first.read_bytes() == second.read_bytes() == SVG_FIXTURE.encode("utf-8")


def test_registry_supports_nested_project_dir_and_checks_manifest_problem_id(tmp_path):
    code_dir = tmp_path / "project" / "code"
    (code_dir / "op_host").mkdir(parents=True)
    (code_dir / "op_kernel").mkdir(parents=True)
    (code_dir / "op_kernel" / "add_tiling.h").write_text("// tiling\n", encoding="utf-8")
    (code_dir / "op_host" / "add.cpp").write_text("// host\n", encoding="utf-8")
    (code_dir / "op_kernel" / "add.cpp").write_text("// kernel\n", encoding="utf-8")
    (tmp_path / "project" / ".cannjudge-project.json").write_text(
        '{"version": 1, "problem_id": "prob-A"}',
        encoding="utf-8",
    )

    files = collect_registry_files(tmp_path, problem_id="prob-A")
    assert files["host_cpp"] == "// host\n"
    assert files["kernel_cpp"] == "// kernel\n"
    assert files["tiling_key_h"] == ""

    with pytest.raises(ValueError, match="不同"):
        collect_registry_files(tmp_path, problem_id="prob-B")


def test_single_file_500kb_gate_warns_above_420kb_and_blocks_above_500kb(tmp_path):
    project(tmp_path)
    client = CANNJudgeClient(tmp_path / "session")
    client.user_id = "test-user"
    client.get_problem = Mock(return_value={"code_template": "npu_kernel_dev"})
    client.get_template = Mock(return_value=template())

    # 430 KB triggers warning but is allowed, and _size_warnings is stripped on wire
    (tmp_path / "kernel.asc").write_text("// " + ("a" * (SINGLE_FILE_WARN_BYTES + 10 * 1024)), encoding="utf-8")
    payload = client.prepare_submission("problem-id", tmp_path)
    assert len(payload["_size_warnings"]) == 1
    assert "kernel.asc" in payload["_size_warnings"][0]
    client.session.post = Mock(return_value=Mock(status_code=200, json=lambda: {"data": {"submissionId": "sub-ok"}}))
    assert client.submit_payload(payload) == "sub-ok"
    assert "_size_warnings" not in client.session.post.call_args.kwargs["json"]

    # > 500 KB hard-blocked for npu_kernel_dev
    (tmp_path / "kernel.asc").write_text("// " + ("a" * (SINGLE_FILE_MAX_BYTES + 1024)), encoding="utf-8")
    with pytest.raises(ValueError, match="500 KB"):
        client.prepare_submission("problem-id", tmp_path)

    # Also test registry 500 KB block and _source_paths preservation + wire stripping
    reg_dir = tmp_path / "reg_op"
    (reg_dir / "op_host").mkdir(parents=True)
    (reg_dir / "op_kernel").mkdir(parents=True)
    (reg_dir / "op_kernel" / "my_tiling.h").write_text("// t\n", encoding="utf-8")
    (reg_dir / "op_host" / "my_host.cpp").write_text("// h\n", encoding="utf-8")
    (reg_dir / "op_kernel" / "my_kernel.cpp").write_text("// k\n", encoding="utf-8")
    fields, src_paths = collect_registry_submission(reg_dir)
    assert src_paths == {
        "tiling_h": "op_kernel/my_tiling.h",
        "host_cpp": "op_host/my_host.cpp",
        "kernel_cpp": "op_kernel/my_kernel.cpp",
    }
    assert fields["kernel_cpp"] == "// k\n"

    client.get_problem = Mock(return_value={"code_template": "registry"})
    reg_payload = client.prepare_submission("prob-reg", reg_dir)
    assert reg_payload["_source_paths"] == src_paths
    client.submit_payload(reg_payload)
    sent_reg = client.session.post.call_args.kwargs["json"]
    assert "_source_paths" not in sent_reg
    assert "_size_warnings" not in sent_reg

    (reg_dir / "op_kernel" / "my_kernel.cpp").write_text("// " + ("b" * (SINGLE_FILE_MAX_BYTES + 1024)), encoding="utf-8")
    with pytest.raises(ValueError, match="500 KB"):
        collect_registry_submission(reg_dir)


def test_gitcode_template_noopapi_multi_file_collection_and_readonly_check(tmp_path):
    code = tmp_path / "project" / "code"
    (code / "op_host").mkdir(parents=True)
    (code / "op_kernel").mkdir(parents=True)
    tpl_files = [
        {"path": "op_host/CMakeLists.txt", "content": "# host cmake\n", "editable": False},
        {"path": "op_host/dw_def.cpp", "content": "// def stub", "editable": True},
        {"path": "op_host/dw_infershape.cpp", "content": "// infer stub", "editable": True},
        {"path": "op_host/dw_tiling.cpp", "content": "// tiling stub", "editable": True},
        {"path": "op_kernel/CMakeLists.txt", "content": "# kernel cmake\n", "editable": False},
        {"path": "op_kernel/dw_tiling_data.h", "content": "// td stub", "editable": True},
        {"path": "op_kernel/dw_tiling_key.h", "content": "// tk stub", "editable": True},
        {"path": "op_kernel/dw.cpp", "content": "// cpp stub", "editable": True},
        {"path": "op_kernel/dw.h", "content": "// h stub", "editable": True},
    ]
    for f in tpl_files:
        p = code / f["path"]
        p.write_text(f["content"] if not f["editable"] else f["content"] + " edited\n", encoding="utf-8")
    # Extra non-template file in op_kernel/ must NOT be auto-submitted for gitcode_template_noopapi
    (code / "op_kernel" / "local_scratch.h").write_text("// scratch only\n", encoding="utf-8")
    (tmp_path / "project" / ".cannjudge-project.json").write_text(
        json.dumps({"version": 1, "problem_id": "prob-dw", "code_template": "gitcode_template_noopapi"}),
        encoding="utf-8",
    )

    client = CANNJudgeClient(tmp_path / "session")
    client.user_id = "u-dw"
    client.get_problem = Mock(return_value={"_id": "prob-dw", "code_template": "gitcode_template_noopapi"})
    client.get_template = Mock(return_value={"data": {"files": tpl_files}})

    payload = client.prepare_submission("prob-dw", tmp_path / "project")
    assert payload["_project_type"] == "gitcode_template_noopapi"
    expected_editable = sorted(f["path"] for f in tpl_files if f["editable"])
    assert [f["path"] for f in payload["files"]] == expected_editable
    assert "op_kernel/local_scratch.h" not in {f["path"] for f in payload["files"]}

    client.session.post = Mock(return_value=Mock(status_code=200, json=lambda: {"data": {"submissionId": "sub-dw"}}))
    assert client.submit_payload(payload) == "sub-dw"
    sent = client.session.post.call_args.kwargs["json"]
    assert set(sent) == {"problemId", "userId", "files"}

    # Modifying a readonly template file is rejected
    (code / "op_host" / "CMakeLists.txt").write_text("# tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="只读"):
        client.prepare_submission("prob-dw", tmp_path / "project")


def test_total_payload_size_and_source_hygiene_guards(tmp_path):
    reg_dir = tmp_path / "reg_hygiene"
    (reg_dir / "op_host").mkdir(parents=True)
    (reg_dir / "op_kernel").mkdir(parents=True)

    # 1) Total payload > 900 KB warns; > 1024 KB blocks (even when each file <= 500 KB)
    (reg_dir / "op_kernel" / "op_tiling.h").write_text("// " + ("a" * (320 * 1024)), encoding="utf-8")
    (reg_dir / "op_kernel" / "tiling_key_op.h").write_text("// " + ("b" * (320 * 1024)), encoding="utf-8")
    (reg_dir / "op_kernel" / "op.cpp").write_text("// " + ("c" * (300 * 1024)), encoding="utf-8")
    (reg_dir / "op_host" / "op.cpp").write_text("void f() { context->SetBlockDim(1U); }\n", encoding="utf-8")

    client = CANNJudgeClient(tmp_path / "session")
    client.user_id = "u-hyg"
    client.get_problem = Mock(return_value={"code_template": "registry"})
    payload = client.prepare_submission("prob-hyg", reg_dir)
    assert any("总提交载荷接近 1024 KB" in w for w in payload["_size_warnings"])

    (reg_dir / "op_host" / "op.cpp").write_text("// " + ("d" * (120 * 1024)), encoding="utf-8")
    with pytest.raises(ValueError, match="1024 KB"):
        client.prepare_submission("prob-hyg", reg_dir)

    # 2) Comments mentioning SIM_CID / aligned(128) and legitimate aligned(16) / SetBlockDim(1U) pass
    (reg_dir / "op_kernel" / "op_tiling.h").write_text("// note: never leave SIM_CID or __attribute__((aligned(128)))\n", encoding="utf-8")
    (reg_dir / "op_kernel" / "tiling_key_op.h").write_text("/* SIM_CID */\n", encoding="utf-8")
    (reg_dir / "op_kernel" / "op.cpp").write_text("struct __attribute__((aligned(16))) S { int x; };\n", encoding="utf-8")
    (reg_dir / "op_host" / "op.cpp").write_text("void f() { context->SetBlockDim(1U); }\n", encoding="utf-8")
    ok_payload = client.prepare_submission("prob-hyg", reg_dir)
    assert ok_payload["_size_warnings"] == []

    # 3) Active SIM_CID stub hard-blocked
    (reg_dir / "op_host" / "op.cpp").write_text('int c = std::getenv("SIM_CID") ? 1 : 0;\n', encoding="utf-8")
    with pytest.raises(ValueError, match="SIM_CID"):
        client.prepare_submission("prob-hyg", reg_dir)

    # 4) Active __attribute__((aligned(128))) emits warning (does NOT hard-block; .o Al check belongs to --elf-gate)
    (reg_dir / "op_host" / "op.cpp").write_text("void f() {}\n", encoding="utf-8")
    (reg_dir / "op_kernel" / "op.cpp").write_text("__attribute__((aligned(128))) void k() {}\n", encoding="utf-8")
    align_warn = client.prepare_submission("prob-hyg", reg_dir)
    assert any("aligned(128)" in w for w in align_warn["_size_warnings"])

    # 5) Non-SIM_CID getenv() emits warning without blocking
    (reg_dir / "op_kernel" / "op.cpp").write_text("void k() {}\n", encoding="utf-8")
    (reg_dir / "op_host" / "op.cpp").write_text('const char* x = std::getenv("MY_DEBUG");\n', encoding="utf-8")
    warn_payload = client.prepare_submission("prob-hyg", reg_dir)
    assert any("getenv" in w for w in warn_payload["_size_warnings"])

    # 6) C++11 alignas(>=64) emits warning without blocking, while alignas(32) produces no warning
    (reg_dir / "op_host" / "op.cpp").write_text("void f() {}\n", encoding="utf-8")
    (reg_dir / "op_kernel" / "op.cpp").write_text("alignas(32) float okBuf[8];\n", encoding="utf-8")
    assert client.prepare_submission("prob-hyg", reg_dir)["_size_warnings"] == []
    (reg_dir / "op_kernel" / "op.cpp").write_text("alignas(64) float badBuf[16];\n", encoding="utf-8")
    alignas_warn = client.prepare_submission("prob-hyg", reg_dir)
    assert any("alignas(64)" in w for w in alignas_warn["_size_warnings"])

    # 7) Single-pass comment stripper: `// /*` must NOT swallow subsequent real code, and string URLs stay intact
    (reg_dir / "op_kernel" / "op.cpp").write_text(
        '// trick /* not a block comment start\n'
        'const char* u = "https://cannjudge.cn";\n'
        'int sim = std::getenv("SIM_CID") ? 1 : 0;\n'
        '/* later comment */\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="SIM_CID"):
        client.prepare_submission("prob-hyg", reg_dir)

    # 8) Wire JSON size catches CJK ensure_ascii=True 2x expansion even when raw UTF-8 total < 1024 KB
    # 100K Chinese chars = 300 KB raw UTF-8, but 600 KB in JSON (\uXXXX) -> 2 files = 600 KB raw / 1200 KB wire!
    cjk_chunk = "// " + ("中" * 100_000) + "\n"
    (reg_dir / "op_kernel" / "op_tiling.h").write_text(cjk_chunk, encoding="utf-8")
    (reg_dir / "op_kernel" / "tiling_key_op.h").write_text(cjk_chunk, encoding="utf-8")
    (reg_dir / "op_kernel" / "op.cpp").write_text("void k() {}\n", encoding="utf-8")
    (reg_dir / "op_host" / "op.cpp").write_text("void f() {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="1024 KB"):
        client.prepare_submission("prob-hyg", reg_dir)

    # 9) prepare_submission validates files exactly ONCE (no duplicate size/hygiene pass)
    (reg_dir / "op_kernel" / "op_tiling.h").write_text("// ok\n", encoding="utf-8")
    (reg_dir / "op_kernel" / "tiling_key_op.h").write_text("// ok\n", encoding="utf-8")
    with patch("omcj.project_files.check_file_size_limits", wraps=__import__("omcj.project_files", fromlist=["check_file_size_limits"]).check_file_size_limits) as spy_sz:
        client.prepare_submission("prob-hyg", reg_dir)
    assert spy_sz.call_count == 1
