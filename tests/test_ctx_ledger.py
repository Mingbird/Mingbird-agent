# -*- coding: utf-8 -*-
"""v3.3.1 A档:上下文-内存账本。

背景:默认 131072 窗口在 32GB UMA 机是实测甜点,但 8GB 卡机器直接撑死
(实测 2026-11-29,本机 Vulkan 核显 UMA,size 差分法:qwen3.5:4b@128K
footprint≈8.1GB;gemma4:e2b 权重 6.2GB+KV 增速 10.1KiB/tok)。账本按
/api/show 模型真实 KV 布局(混合 SWA)估占用,按运行形态取预算(CUDA=空闲
显存,Vulkan/UMA=系统内存),AUTO 档(AGENT_CTX 未显式设置)推荐安全窗口;
显式设置只对账+警告,不接管(用户定案不被静默改写)。"""

import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import ollama_agent as A

# ---------- KV 布局:公式与 2026-11-29 本机实测对照 ----------

def test_kv_layout_qwen35_per_layer_array():
    """qwen3.5:4b 真实形态:head_count_kv=[0,0,0,4]*8, key_length=256。
    斜率=4B×256×Σ(32)=32768 B/tok(32KiB);实测增速 39.7KiB/tok,差=计算缓冲,
    ×1.25 余量后 40KiB ≈ 实测 ✓。SWA 层常数按 0(窗口未暴露→偏小=推荐偏小,安全向)。"""
    mi = {"general.architecture": "qwen35", "qwen35.block_count": 32,
          "qwen35.attention.head_count_kv": [0, 0, 0, 4] * 8,
          "qwen35.attention.key_length": 256}
    slope, swa = A._kv_layout(mi)
    assert slope == 4 * 256 * 32 == 32768
    assert swa == 0


def test_kv_layout_gemma4_swa_pattern():
    """gemma4:e2b 真实形态:pattern 5:1(28 滑窗+7 全注意力),key_length=512,
    key_length_swa=256, sliding_window=512。斜率=7×4×1×512=14336 B/tok
    (实测 10.1KiB/tok,偏保守=安全向);常数=28×4×1×256×512=14MiB。"""
    pattern = [True, True, True, True, False] * 7
    mi = {"general.architecture": "gemma4", "gemma4.block_count": 35,
          "gemma4.attention.head_count_kv": 1,
          "gemma4.attention.key_length": 512,
          "gemma4.attention.key_length_swa": 256,
          "gemma4.attention.sliding_window": 512,
          "gemma4.attention.sliding_window_pattern": pattern}
    slope, swa = A._kv_layout(mi)
    assert slope == 7 * 4 * 512 == 14336
    assert swa == 28 * 4 * 256 * 512 == 14_680_064


def test_kv_layout_dense_scalar():
    """稠密标量形态:每层同 KV 头,无滑窗。"""
    mi = {"general.architecture": "llama", "llama.block_count": 32,
          "llama.attention.head_count_kv": 8, "llama.attention.key_length": 128}
    slope, swa = A._kv_layout(mi)
    assert slope == 32 * 4 * 8 * 128 and swa == 0


def test_kv_layout_garbage_returns_none():
    assert A._kv_layout({}) is None
    assert A._kv_layout({"general.architecture": "x"}) is None


def test_kv_est_delta_is_slope_only():
    """常数项(SWA 滑窗)不随 ctx 增长:两点差分=斜率×Δctx。"""
    mi = {"general.architecture": "gemma4", "gemma4.block_count": 35,
          "gemma4.attention.head_count_kv": 1, "gemma4.attention.key_length": 512,
          "gemma4.attention.key_length_swa": 256,
          "gemma4.attention.sliding_window": 512,
          "gemma4.attention.sliding_window_pattern": [True] * 4 + [False]}
    e1, e2 = A._kv_est_bytes(mi, 4096), A._kv_est_bytes(mi, 32768)
    assert e2 - e1 == (1 * 4 * 512) * (32768 - 4096)


# ---------- 预算与账本行为 ----------

def test_mem_budget_uma_path(monkeypatch):
    """无 nvidia-smi → UMA/系统内存口径(本机 Vulkan 核显形态)。"""
    import shutil as _sh
    monkeypatch.setattr(_sh, "which", lambda name: None)
    b, label = A._mem_budget_bytes()
    assert b > 0 and "RAM" in label


_MOCK_MI = {"general.architecture": "qwen35", "qwen35.block_count": 32,
            "qwen35.attention.head_count_kv": [0, 0, 0, 4] * 8,
            "qwen35.attention.key_length": 256}


def _mock_ledger_env(monkeypatch, weights=2 * 2 ** 30, budget=8 * 2 ** 30):
    # v3.3.2:账本入口新增引擎门禁(cloud_provider/backend_openai 非空→跳过——
    # 云端/OpenAI 兼容引擎的模型名在本地 ollama 无权重,/api/show 必 404,
    # 2026-12-08 用户实机报告每任务一行"[ctx-ledger] 跳过: HTTPError"噪声)。
    # 本机 config.json 已启用 cloud,不钉配置缓存则门禁吞掉全部账本断言
    # (套件依赖机器状态,违反确定性铁律)。
    monkeypatch.setattr(A.appconfig, "_cache", {"local_backend": {"type": "ollama"}})
    monkeypatch.setattr(A, "_ollama_json",
                        lambda path, payload, timeout=600: {"model_info": dict(_MOCK_MI)})
    monkeypatch.setattr(A, "_weights_bytes", lambda model, mi: (weights, "manifest"))
    monkeypatch.setattr(A, "_mem_budget_bytes", lambda: (budget, "RAM(UMA)"))


def test_ctx_ledger_auto_rebinds(monkeypatch):
    """AUTO 档:按预算取阶梯最大满足档并改写 CTX_BUDGET + 回写 env
    (并行子代理经 dict(os.environ) 继承解析值)。8GB 预算 + 2G 权重 +
    qwen 斜率 32KiB/tok → 64K(需 5.6G ≤ 6.8G;128K 需 8.2G 超限)。"""
    monkeypatch.setattr(A, "_CTX_EXPLICIT", False)
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    monkeypatch.setenv("AGENT_CHILD_SANDBOX", "")
    monkeypatch.delenv("AGENT_CTX", raising=False)
    _mock_ledger_env(monkeypatch)
    A._ctx_ledger("qwen3.5:4b")
    assert A.CTX_BUDGET == 65536
    assert os.environ["AGENT_CTX"] == "65536"
    monkeypatch.delenv("AGENT_CTX", raising=False)


def test_ctx_ledger_explicit_warns_but_never_touches(monkeypatch, capsys):
    """显式 AGENT_CTX:只对账+警告,预算不足也绝不改 CTX_BUDGET(用户定案)。"""
    monkeypatch.setattr(A, "_CTX_EXPLICIT", True)
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    monkeypatch.setenv("AGENT_CHILD_SANDBOX", "")
    _mock_ledger_env(monkeypatch)
    A._ctx_ledger("qwen3.5:4b")
    out = capsys.readouterr().out
    assert "⚠️" in out and "建议" in out
    assert A.CTX_BUDGET == 131072


def test_ctx_ledger_uma_32g_keeps_128k(monkeypatch):
    """定案保护:32GB UMA 可用 + qwen 斜率 → 维持 131072 不回退。"""
    monkeypatch.setattr(A, "_CTX_EXPLICIT", False)
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    monkeypatch.setenv("AGENT_CHILD_SANDBOX", "")
    monkeypatch.delenv("AGENT_CTX", raising=False)
    _mock_ledger_env(monkeypatch, weights=2.7 * 2 ** 30, budget=20 * 2 ** 30)
    A._ctx_ledger("qwen3.5:4b")
    assert A.CTX_BUDGET == 131072
    monkeypatch.delenv("AGENT_CTX", raising=False)


def test_ctx_ledger_skips_child_sandbox(monkeypatch):
    """并行子代理:不探测不接管(父进程解析值经 env 继承)。"""
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    monkeypatch.setenv("AGENT_CHILD_SANDBOX", "1")
    monkeypatch.setattr(A.appconfig, "_cache", {"local_backend": {"type": "ollama"}})
    called = []
    monkeypatch.setattr(A, "_ollama_json",
                        lambda *a, **k: called.append(a) or (_ for _ in ()).throw(AssertionError("called")))
    A._ctx_ledger("m")
    assert called == []


def test_ctx_ledger_skips_cloud_engine(monkeypatch, capsys):
    """v3.3.2 issue 修复(2026-12-08 用户实机):云端模式下 GUI 把云端模型名
    传下来,账本对本地 ollama 发 /api/show 必 404 → 每任务一行噪声。云端引擎
    没有本地权重,账本不适用:直接跳过,零探测零输出。"""
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    monkeypatch.setenv("AGENT_CHILD_SANDBOX", "")
    monkeypatch.setattr(A.appconfig, "_cache",
                        {"cloud": {"enabled": True,
                                   "base_url": "https://example.invalid/v1",
                                   "model": "remote-model"}})

    def boom(*a, **k):
        raise AssertionError("云端模式不得探测本地 ollama")
    monkeypatch.setattr(A, "_ollama_json", boom)
    A._ctx_ledger("remote-model")
    assert A.CTX_BUDGET == 131072
    assert capsys.readouterr().out == ""          # 零噪声(404 行消失)


def test_ctx_ledger_skips_openai_engine(monkeypatch, capsys):
    """v3.3.2:OpenAI 兼容本地引擎(LM Studio/llama.cpp/vLLM)同判——ollama
    不在推理路径上,模型名对本地 ollama 无意义,跳过。"""
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    monkeypatch.setenv("AGENT_CHILD_SANDBOX", "")
    monkeypatch.setattr(A.appconfig, "_cache",
                        {"local_backend": {"type": "openai",
                                           "base_url": "http://127.0.0.1:1234/v1"}})

    def boom(*a, **k):
        raise AssertionError("OpenAI 兼容引擎不得探测本地 ollama")
    monkeypatch.setattr(A, "_ollama_json", boom)
    A._ctx_ledger("some-lm-model")
    assert A.CTX_BUDGET == 131072
    assert capsys.readouterr().out == ""


def test_ctx_ledger_silent_on_failure(monkeypatch, capsys):
    """任何失败静默跳过:账本绝不把会话搞挂。"""
    monkeypatch.setattr(A, "_CTX_EXPLICIT", False)
    monkeypatch.setattr(A, "CTX_BUDGET", 131072)
    monkeypatch.setenv("AGENT_CHILD_SANDBOX", "")
    monkeypatch.setattr(A.appconfig, "_cache", {"local_backend": {"type": "ollama"}})

    def boom(*a, **k):
        raise OSError("server down")
    monkeypatch.setattr(A, "_ollama_json", boom)
    A._ctx_ledger("m")
    assert A.CTX_BUDGET == 131072
    assert "跳过" in capsys.readouterr().out


# ---------- ensure_ollama 的 KV 生命周期默认 ----------

def test_ensure_ollama_kv_env_defaults(monkeypatch, tmp_path):
    """本进程拉起 serve 时注入 KV 默认(FA=1/q8_0/NUM_PARALLEL=1);
    用户配置层显式值原样保留(setdefault 语义,q4_0 覆盖 q8_0)。"""
    captured = {}

    def fake_popen(cmd, **kw):
        captured["env"] = kw.get("env")
        return type("P", (), {"pid": 0})()

    calls = {"n": 0}

    def fake_open(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("down")          # 探测:服务不可达 → 走拉起分支
        return type("R", (), {"read": lambda self: b'{"models":[]}'})()

    monkeypatch.setattr(A.appconfig, "local_open", fake_open)
    monkeypatch.setattr(A, "_find_ollama_exe", lambda: str(tmp_path / "ollama.exe"))
    monkeypatch.setattr(A.appconfig, "ollama_env", lambda: {"OLLAMA_KV_CACHE_TYPE": "q4_0"})
    monkeypatch.setattr(A, "_ollama_app_models_dir", lambda: None)
    monkeypatch.setattr(A.subprocess, "Popen", fake_popen)
    (tmp_path / "ollama.exe").write_bytes(b"x")
    assert A.ensure_ollama(timeout=3) is True
    env = captured["env"]
    assert env["OLLAMA_FLASH_ATTENTION"] == "1"
    assert env["OLLAMA_KV_CACHE_TYPE"] == "q4_0"
    assert env["OLLAMA_NUM_PARALLEL"] == "1"


# ---------- GUI 自动档接线(源钉) ----------

def test_gui_auto_ctx_wiring():
    src = open(os.path.join(_HERE, "agent_gui.py"), encoding="utf-8").read()
    assert '_t("自动"), 16384, 32768' in src                       # 下拉框首项=自动
    assert '0 if ctx.get() == _t("自动") else int(ctx.get())' in src  # 保存哨兵 0
    assert 'if self.prefs.get("ctx"):' in src                      # spawn 条件透传
    assert '"ctx": 0' in src                                       # 新装默认=自动
